import { type ReactNode, useEffect, useRef, useState } from "react";
import {
  compileGenerationPrompt,
  createScriptVersion,
  type GenerationRatio,
  type GenerationVersion,
  getLatestGenerationPrompt,
  getLatestProjectShotCards,
  type PromptGenerationContext,
  type PromptReferencePlanItem,
} from "../api";
import { anchorReplicaPromptToFirstFrame } from "./promptIdentity";
import { hasRef2vaStructure } from "./referencePrompt";
import { Button, Icon } from "./ui";
import {
  type OptimizationReview,
  usePromptOptimization,
} from "./usePromptOptimization";
import "./prompt-editor.css";

export type FinalReplicaSnapshot = {
  promptVersion?: GenerationVersion;
  inputKey: string;
  versionId: string;
  scriptVersionId: string;
  shotCardVersionId: string;
};

export type ReplicaPreflightCheck = {
  id: string;
  label: string;
  passed: boolean;
  reason: string;
  blocking?: boolean;
};

export function ReplicaPreflightChecklist({
  checks,
}: {
  checks: ReplicaPreflightCheck[];
}) {
  const blocking = checks.filter(
    (check) => !check.passed && check.blocking !== false,
  ).length;
  const warnings = checks.filter(
    (check) => !check.passed && check.blocking === false,
  ).length;
  return (
    <section className="replica-preflight" aria-label="生成前检查">
      <div className="replica-preflight__summary" aria-live="polite">
        <strong>生成前检查</strong>
        <span>
          {blocking
            ? `还需完成 ${blocking} 项${warnings ? ` · ${warnings} 项建议` : ""}`
            : warnings
              ? `可继续 · ${warnings} 项建议`
              : "全部通过"}
        </span>
      </div>
      <ul>
        {checks.map((check) => (
          <li
            className={
              check.passed
                ? "is-passed"
                : check.blocking === false
                  ? "is-warning"
                  : "is-blocked"
            }
            key={check.id}
          >
            <span aria-hidden="true">{check.passed ? "✓" : "!"}</span>
            <span>
              <strong>{check.label}</strong>
              <small>{check.passed ? "已完成" : check.reason}</small>
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function replicaInputKey(input: {
  projectId: string;
  scriptText: string;
  firstFrameAssetId: string;
  duration: number;
  resolution: "768P" | "2K";
  ratio: GenerationRatio;
  shotCardVersionId?: string;
  analysisVersionId?: string;
  firstFrameSelectionVersionId?: string;
}) {
  return JSON.stringify(input);
}

/**
 * 开场衔接的初始文案（用户可改）。
 *
 * 选了后段画面时服务端必然要求填写开场衔接，空框会让用户面对「请说明如何从该
 * 画面开始」却无从下手，合成直接被卡在 409；给一段描述源片动作连续性的默认值，
 * 用户认可就能直接合成，不认可再改写。只用于「后段画面」分支——开场画面
 * （≈0 秒）本身不需要衔接说明，保持可选且为空。
 */
export const DEFAULT_OPENING_ACTION =
  "人物从所选画面中的姿态自然起步，镜头沿用原片的运动方向与节奏，平滑衔接到之后的动作，不出现跳变或瞬移。";

/** Shared final step for all replica entry points; compilation is always explicit. */
export function ReplicaFinalPromptControls({
  input,
  sourceDuration = 0,
  sourceFrameTimestamp,
  showScriptPreview = true,
  scriptConfirmed,
  value,
  onChange,
  snapshot,
  onPrepared,
  readOnly = false,
  restoreEnabled = true,
  upstreamChecks = [],
}: {
  input: Parameters<typeof replicaInputKey>[0];
  sourceDuration?: number;
  sourceFrameTimestamp?: number;
  showScriptPreview?: boolean;
  scriptConfirmed?: boolean;
  value: string;
  onChange: (text: string) => void;
  snapshot: FinalReplicaSnapshot | null;
  onPrepared: (snapshot: FinalReplicaSnapshot | null) => void;
  readOnly?: boolean;
  restoreEnabled?: boolean;
  upstreamChecks?: ReplicaPreflightCheck[];
}) {
  const key = replicaInputKey(input);
  const { analysisVersionId, firstFrameSelectionVersionId } = input;
  const promptScope =
    analysisVersionId && firstFrameSelectionVersionId && input.shotCardVersionId
      ? {
          analysis_id: analysisVersionId,
          shot_card_version_id: input.shotCardVersionId,
          first_frame_selection_version_id: firstFrameSelectionVersionId,
        }
      : undefined;
  // 分镜版本还在异步读取时，先用草稿里的版本比对指纹，避免误选项目最新稿。
  const savedSnapshot = (
    analysisVersionId
      ? snapshot?.inputKey === key &&
        snapshot.promptVersion?.payload.source_analysis_version_id ===
          analysisVersionId
      : snapshot?.inputKey ===
          replicaInputKey({
            ...input,
            shotCardVersionId:
              input.shotCardVersionId ?? snapshot?.shotCardVersionId,
          }) || snapshot?.promptVersion?.project_id === input.projectId
  )
    ? snapshot
    : null;
  const snapshotPayload = savedSnapshot?.promptVersion?.payload;
  const [confirmedKey, setConfirmedKey] = useState(
    savedSnapshot?.inputKey ?? "",
  );
  const confirmed = scriptConfirmed ?? confirmedKey === key;
  const [scale, setScale] = useState(
    snapshotPayload?.timeline_policy === "scale_confirmed",
  );
  const [openingAction, setOpeningAction] = useState(
    String(snapshotPayload?.opening_action ?? ""),
  );
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState<{
    text: string;
    snapshot: FinalReplicaSnapshot;
  } | null>(null);
  const current = useRef({ key, value, snapshot: savedSnapshot });
  current.current = { key, value, snapshot: savedSnapshot };
  const operation = useRef(0);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // 服务端是门禁的唯一裁判。它拒绝后把对应的补救控件显示出来，否则前端算出的源时长
  // 或时间戳与服务端一分叉，用户就只能看到一句报错、找不到修正入口。判定记在当时的
  // inputKey 上，换首帧或时长后自动失效，与 confirmedKey / snapshot 的口径一致。
  const [alignmentConflictKey, setAlignmentConflictKey] = useState("");
  const [compressionConflictKey, setCompressionConflictKey] = useState("");
  // 与父组件 finalReady 同源：快照在、正文被清空时不算就绪，
  // 「已就绪 / 待合成」不能与下游按钮的口径脱节。
  const ready = Boolean(value.trim()) && snapshot?.inputKey === key;
  const requiresCompression =
    compressionConflictKey === key || sourceDuration > input.duration + 0.25;
  const extendsEnding =
    sourceDuration > 0 && sourceDuration < input.duration - 0.25;
  // 服务端把「未知时间戳」(-1) 与「中段帧」(>0.25) 一起判为必须填开场衔接。草稿里的
  // 时间戳没有恢复路径，未知是常态；把未知当成 0（视频开头）会在该必填时藏起输入框。
  const requiresOpeningAction =
    alignmentConflictKey === key ||
    sourceFrameTimestamp === undefined ||
    sourceFrameTimestamp < 0 ||
    sourceFrameTimestamp > 0.25;
  // 后段画面给默认开场衔接：用户不写也能合成，写了就按用户版本走。
  const defaultOpeningAction = requiresOpeningAction
    ? DEFAULT_OPENING_ACTION
    : "";
  const preflightChecks: ReplicaPreflightCheck[] = [
    ...upstreamChecks,
    {
      id: "project",
      label: "来源视频",
      passed: Boolean(input.projectId),
      reason: "请先上传或选择来源视频。",
    },
    {
      id: "shot-version",
      label: "拆解分镜",
      passed: Boolean(input.shotCardVersionId),
      reason: "请先完成视频拆解并保存有效分镜。",
    },
    {
      id: "first-frame",
      label: "首帧选择",
      passed: Boolean(input.firstFrameAssetId),
      reason: "请先完成首帧置换并选定图片。",
    },
    {
      id: "script-confirmed",
      label: "口播文案",
      passed: confirmed,
      blocking: false,
      reason: input.scriptText.trim()
        ? "请在口播文案区域点击“确认”。"
        : "请确认本视频无口播。",
    },
    // 口播字数不再设门禁（服务端同步取消）。长度与时长的匹配由服务端编译时
    // 把文案按镜头切分到时间轴上承担，而不是在入口拒绝用户的文案。
    {
      id: "timeline",
      label: "视频时长",
      passed: !requiresCompression || scale,
      // 这里的 input.duration 是目标输出时长，不是系统上限。旧文案「源视频长于 N 秒」
      // 会让人以为 N 是个固定限制，必须把两个时长都写出来才说得清要调什么。
      reason: `源视频 ${sourceDuration.toFixed(1)} 秒长于目标时长 ${input.duration} 秒，请调整时长或确认压缩时间线。`,
    },
    {
      id: "opening-action",
      label: "开场衔接",
      passed: !requiresOpeningAction || Boolean(openingAction.trim()),
      reason:
        sourceFrameTimestamp === undefined || sourceFrameTimestamp < 0
          ? "首帧时间点未知，请说明如何从该画面开始。"
          : "所选首帧不是视频开头，请填写开场衔接。",
    },
  ];
  const blockingChecks = preflightChecks.filter(
    (check) => !check.passed && check.blocking !== false,
  );
  const preparedCallback = useRef(onPrepared);
  preparedCallback.current = onPrepared;
  const changeCallback = useRef(onChange);
  changeCallback.current = onChange;
  // 默认开场衔接只在「用户没动过这个框」时生效：用户一旦改过就永不再覆盖；
  // 从草稿恢复的值（用户之前写的）也视为已动过，不进默认填充。
  const openingTouched = useRef(Boolean(snapshotPayload));
  useEffect(() => {
    if (!snapshotPayload || openingTouched.current || operation.current > 0)
      return;
    // 云端草稿可能晚于控件挂载到达；只补初始选择，不覆盖本次主动编辑。
    openingTouched.current = true;
    setScale(snapshotPayload.timeline_policy === "scale_confirmed");
    setOpeningAction(String(snapshotPayload.opening_action ?? ""));
  }, [snapshotPayload]);
  const autoOpeningAction = useRef("");
  const openingActionRef = useRef(openingAction);
  openingActionRef.current = openingAction;
  useEffect(() => {
    if (openingTouched.current) return;
    const currentOpening = openingActionRef.current;
    if (currentOpening === defaultOpeningAction) return;
    // 既不是默认值也不是上次自动填的值 = 外部写入（草稿恢复），不动它。
    if (currentOpening.trim() && currentOpening !== autoOpeningAction.current)
      return;
    autoOpeningAction.current = defaultOpeningAction;
    // 默认值填充不是用户修改；首帧等真实输入变化由 inputKey 判定旧稿失效。
    setOpeningAction(defaultOpeningAction);
  }, [defaultOpeningAction]);
  useEffect(() => {
    let active = true;
    const revision = operation.current;
    // 完整草稿保留已有选择；旧指纹快照仍需从同一保存版本补齐选择。
    if (
      !restoreEnabled ||
      !input.projectId ||
      !input.firstFrameAssetId ||
      (analysisVersionId &&
        (!input.shotCardVersionId || !firstFrameSelectionVersionId)) ||
      (!analysisVersionId && current.current.snapshot?.promptVersion)
    )
      return;
    void Promise.resolve()
      .then(() =>
        analysisVersionId &&
        input.shotCardVersionId &&
        firstFrameSelectionVersionId
          ? getLatestGenerationPrompt(input.projectId, {
              analysis_id: analysisVersionId,
              shot_card_version_id: input.shotCardVersionId,
              first_frame_selection_version_id: firstFrameSelectionVersionId,
            })
          : getLatestGenerationPrompt(input.projectId),
      )
      .then((state) => {
        const version = state.version;
        const payload = version?.payload;
        if (
          !active ||
          revision !== operation.current ||
          (!analysisVersionId && current.current.snapshot?.promptVersion) ||
          !version ||
          state.stale ||
          !payload?.final_composition
        )
          return;
        const restoredSnapshot = current.current.snapshot;
        if (
          !analysisVersionId &&
          restoredSnapshot &&
          restoredSnapshot.versionId !== version.id
        )
          return;
        if (
          payload.confirmed_script_text !== input.scriptText.trim() ||
          payload.first_frame_asset_id !== input.firstFrameAssetId ||
          payload.output_duration_seconds !== input.duration ||
          payload.resolution !== input.resolution ||
          payload.ratio !== input.ratio ||
          (analysisVersionId &&
            (version.project_id !== input.projectId ||
              payload.source_analysis_version_id !== analysisVersionId ||
              payload.first_frame_selection_version_id !==
                firstFrameSelectionVersionId)) ||
          (input.shotCardVersionId &&
            payload.shot_card_version_id !== input.shotCardVersionId)
        )
          return;
        setConfirmedKey(restoredSnapshot?.inputKey ?? key);
        setScale(payload.timeline_policy === "scale_confirmed");
        setOpeningAction(String(payload.opening_action ?? ""));
        const prepared = {
          inputKey: key,
          versionId: version.id,
          promptVersion: version,
          scriptVersionId: String(payload.script_version_id),
          shotCardVersionId: String(payload.shot_card_version_id),
        };
        if (analysisVersionId) {
          // 诊断回执按服务端保存的正文核对，界面展示和提交必须使用同一文本。
          const text = String(payload.prompt_text ?? "");
          if (!text.trim()) return;
          if (current.current.value.trim() && current.current.value !== text) {
            setPending({ text, snapshot: prepared });
            setMessage("已找到同版终稿，请核对后采用。");
            return;
          }
          if (!current.current.value.trim()) changeCallback.current(text);
          preparedCallback.current(prepared);
          return;
        }
        if (restoredSnapshot) {
          // 补回控件选择不是产生新终稿，避免父层把手写正文标为编译结果。
          openingTouched.current = true;
          return;
        }
        preparedCallback.current(prepared);
      })
      .catch((error: unknown) => {
        if (
          !active ||
          revision !== operation.current ||
          current.current.snapshot
        )
          return;
        setMessage(
          error instanceof Error
            ? `历史终稿读取失败：${error.message}`
            : "历史终稿读取失败，可重新合成。",
        );
      });
    return () => {
      active = false;
    };
  }, [
    key,
    input.projectId,
    input.firstFrameAssetId,
    input.scriptText,
    input.duration,
    input.resolution,
    input.ratio,
    input.shotCardVersionId,
    analysisVersionId,
    firstFrameSelectionVersionId,
    restoreEnabled,
  ]);
  async function compose() {
    if (
      busy ||
      readOnly ||
      blockingChecks.length > 0 ||
      (analysisVersionId && !promptScope)
    )
      return;
    operation.current += 1;
    // S6：清空前的终稿与候选稿留档——重新合成失败时本次没有产出新稿，
    // 不能把用户手里已经就绪的稿子被一次失败的尝试抹掉。
    const previous = { pending, snapshot };
    setPending(null);
    setBusy(true);
    onPrepared(null);
    setMessage("");
    const start = { key, value };
    try {
      const shots =
        input.shotCardVersionId ||
        (!analysisVersionId
          ? (await getLatestProjectShotCards(input.projectId))?.id
          : undefined);
      if (!shots) throw new Error("请先完成视频拆解和分镜准备。");
      if (!mounted.current || current.current.key !== start.key) return;
      const script = await createScriptVersion(input.projectId, {
        source: input.scriptText.trim() ? "custom" : "no_narration",
        text: input.scriptText,
        shot_card_version_id: shots,
        ...(analysisVersionId && { analysis_id: analysisVersionId }),
      });
      if (!mounted.current || current.current.key !== start.key) return;
      const result = await compileGenerationPrompt(input.projectId, {
        script_version_id: script.id,
        shot_card_version_id: shots,
        first_frame_asset_id: input.firstFrameAssetId,
        output_duration_seconds: input.duration,
        resolution: input.resolution,
        ratio: input.ratio,
        timeline_policy: scale ? "scale_confirmed" : "preserve",
        opening_action: openingAction,
        ...promptScope,
      });
      if (!mounted.current || current.current.key !== start.key) return;
      if (
        promptScope &&
        (result.project_id !== input.projectId ||
          result.payload.source_analysis_version_id !==
            promptScope.analysis_id ||
          result.payload.first_frame_selection_version_id !==
            promptScope.first_frame_selection_version_id ||
          result.payload.shot_card_version_id !==
            promptScope.shot_card_version_id ||
          result.payload.first_frame_asset_id !== input.firstFrameAssetId)
      )
        throw new Error("终稿与已确认的拆解、分镜或首帧不一致。");
      const compiledText = String(result.payload.prompt_text ?? "");
      const text = promptScope
        ? compiledText
        : anchorReplicaPromptToFirstFrame(compiledText);
      const prepared = {
        inputKey: key,
        versionId: result.id,
        promptVersion: result,
        scriptVersionId: script.id,
        shotCardVersionId: shots,
      };
      if (current.current.value !== start.value || start.value.trim()) {
        setPending({ text, snapshot: prepared });
        onPrepared(null);
        setMessage("新稿已就绪，当前正文保留；核对后采用新稿。");
      } else {
        onChange(text);
        onPrepared(prepared);
        setMessage("最终提示词已合成，请核对正文、首帧和费用后提交。");
      }
    } catch (error) {
      if (mounted.current) {
        const code = (error as { code?: string } | null)?.code;
        if (code === "FIRST_FRAME_ALIGNMENT_REQUIRED")
          setAlignmentConflictKey(start.key);
        if (code === "TIMELINE_CONFIRMATION_REQUIRED")
          setCompressionConflictKey(start.key);
        setMessage(error instanceof Error ? error.message : "最终合成失败");
        // S6：失败回滚到进入合成前的状态（输入已变化时旧快照不再适用，不回滚）。
        if (current.current.key === start.key) {
          if (previous.snapshot?.inputKey === start.key)
            onPrepared(previous.snapshot);
          if (previous.pending) setPending(previous.pending);
        }
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  }
  return (
    <section className="replica-final-controls" aria-label="最终提示词合成">
      <ReplicaPreflightChecklist checks={preflightChecks} />
      {showScriptPreview ? <pre>{input.scriptText || "无口播"}</pre> : null}
      {scriptConfirmed === undefined && (
        <label>
          <input
            type="checkbox"
            disabled={readOnly || busy}
            checked={confirmedKey === key}
            onChange={(event) => {
              setConfirmedKey(event.target.checked ? key : "");
              if (!event.target.checked) {
                operation.current += 1;
                onPrepared(null);
              }
            }}
          />
          {input.scriptText.trim() ? "采用这份文案" : "本视频无口播"}
        </label>
      )}
      {requiresCompression ? (
        <label>
          <input
            type="checkbox"
            disabled={readOnly || busy}
            checked={scale}
            onChange={(event) => {
              operation.current += 1;
              setPending(null);
              setScale(event.target.checked);
              onPrepared(null);
            }}
          />
          {/* 服务端判定需要压缩、而前端算不出源时长时，不能显示「将 0.0 秒压缩到」。 */}
          {sourceDuration > input.duration
            ? `将 ${sourceDuration.toFixed(1)} 秒内容压缩到 ${input.duration} 秒`
            : `确认将源视频内容压缩到 ${input.duration} 秒`}
        </label>
      ) : null}
      {extendsEnding ? <p>按目标时长放慢节奏。</p> : null}
      {requiresOpeningAction ? (
        <label>
          开场衔接
          <textarea
            value={openingAction}
            disabled={readOnly || busy}
            placeholder="例如：以当前首帧为起点，人物保持现有姿态，镜头缓慢推进，随后自然衔接到原视频的第一个动作。"
            onChange={(event) => {
              operation.current += 1;
              setPending(null);
              openingTouched.current = true;
              setOpeningAction(event.target.value);
              onPrepared(null);
            }}
          />
        </label>
      ) : (
        <details>
          <summary>高级设置</summary>
          <label>
            开场衔接（可选）
            <textarea
              value={openingAction}
              disabled={readOnly || busy}
              placeholder="例如：人物从首帧姿态自然起步，镜头跟随并衔接到原视频动作。"
              onChange={(event) => {
                operation.current += 1;
                setPending(null);
                openingTouched.current = true;
                setOpeningAction(event.target.value);
                onPrepared(null);
              }}
            />
          </label>
        </details>
      )}
      <button
        type="button"
        className="replica-final-compose"
        disabled={readOnly || busy || blockingChecks.length > 0}
        onClick={() => void compose()}
      >
        {busy ? "正在合成…" : ready ? "重新合成" : "合成最终提示词"}
      </button>
      <p role="status">
        {ready ? "已就绪" : "待合成"}。{message}
      </p>
      {pending && (
        <details open>
          <summary>核对新稿（当前编辑保留）</summary>
          <pre>{pending.text}</pre>
          <button
            type="button"
            disabled={pending.snapshot.inputKey !== key || readOnly}
            onClick={() => {
              onChange(pending.text);
              onPrepared(pending.snapshot);
              setPending(null);
            }}
          >
            采用这份最终稿
          </button>
        </details>
      )}
    </section>
  );
}

// 音频用途快捷项：与服务端默认「音色参考」同口径，用户点选后按该用途重新生成。
// 系统不分析音轨内容，所以这里只给「怎么说」，不给「听起来像什么」的判断。
const AUDIO_PURPOSE_CHIPS = [
  "音色参考",
  "节奏参考",
  "环境音参考",
  "不用它的声音",
];

/** 核对区里素材用途一行的说法：区分「系统按默认值生成」与「系统看图判断」。 */
function planPurposeLine(
  item: PromptReferencePlanItem,
  note: string | undefined,
): string {
  if (note === "AUDIO_PURPOSE_INFERRED")
    return `用途「${item.purpose}」 · 系统未分析音轨，待你确认`;
  if (note === "REFERENCE_PURPOSE_UNDECLARED")
    return "用途未填 · 系统按画面内容判断";
  return `用途「${item.purpose}」`;
}

/** 生成结果核对区：把「系统替你补了什么」摊开，用户核对后再提交。 */
function PromptReview({
  value,
  review,
  referenceStructured,
  actionLabel,
  assetNames,
  onPurposeChange,
  readOnly,
  busy,
  onRegenerate,
  onFocusEditor,
}: {
  value: string;
  review: OptimizationReview;
  referenceStructured: boolean;
  actionLabel: string;
  assetNames?: Record<string, string>;
  onPurposeChange?: (assetId: string, purpose: string) => void;
  readOnly: boolean;
  busy: boolean;
  onRegenerate: () => void;
  onFocusEditor: () => void;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const notesByAlias = new Map(
    review.needsConfirmation.map((item) => [item.alias ?? "", item.code]),
  );
  const pendingAudio = review.referencePlan.filter(
    (item) => notesByAlias.get(item.alias) === "AUDIO_PURPOSE_INFERRED",
  );
  const shots = value.match(/\[Shot \d+\]/g)?.length ?? 0;
  const status = [
    "✓ 结构自检通过",
    referenceStructured ? "六段齐全" : null,
    review.referencePlan.length ? "标签已绑定" : null,
    shots ? `${shots} 个镜头` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <section className="h3-prompt-review" aria-label="生成结果核对">
      <header className="h3-review-head">
        <strong>生成结果核对</strong>
        <span className="h3-review-status">{status}</span>
        <Button
          variant="quiet"
          onClick={() => setCollapsed((previous) => !previous)}
        >
          {collapsed ? "展开" : "收起"}
        </Button>
      </header>
      {collapsed ? null : (
        <>
          <div className="h3-review-grid">
            {review.referencePlan.length ? (
              <div className="h3-review-block">
                <span className="h3-review-title">
                  素材对齐（{review.referencePlan.length}）
                </span>
                <ul className="h3-review-list">
                  {review.referencePlan.map((item) => (
                    <li key={item.asset_id}>
                      <span>
                        <code>
                          {item.alias} → {item.label}
                        </code>{" "}
                        {assetNames?.[item.asset_id] ?? ""}
                      </span>
                      <span>
                        <em>
                          {planPurposeLine(item, notesByAlias.get(item.alias))}
                        </em>
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {review.assumptions.length ? (
              <div className="h3-review-block">
                <span className="h3-review-title">
                  假设清单（{review.assumptions.length}）
                  <small>需求没提到的信息，按下列假设生成</small>
                </span>
                <ol className="h3-review-list">
                  {review.assumptions.map((item) => (
                    <li key={`${item.code}:${item.message}`}>{item.message}</li>
                  ))}
                </ol>
                <span className="h3-review-note">
                  {`要调整就改上面的需求或直接编辑提示词，再点「${actionLabel}」重新生成；重新生成会覆盖当前文字，可用「撤销」还原。`}
                </span>
              </div>
            ) : null}
          </div>
          {pendingAudio.map((item) => (
            <div className="h3-review-audio" key={item.asset_id}>
              <span className="h3-review-title is-warn">音频用途待确认</span>
              <p>
                <code>
                  {item.alias} → {item.label}
                </code>{" "}
                {`已按「${item.purpose}」写入提示词。系统不会分析音轨内容，请确认或改选一项。`}
              </p>
              {onPurposeChange ? (
                <div className="creation-purpose-chips">
                  {AUDIO_PURPOSE_CHIPS.map((term) => (
                    <button
                      type="button"
                      key={term}
                      className={item.purpose === term ? "is-on" : undefined}
                      disabled={readOnly || busy}
                      onClick={() => onPurposeChange(item.asset_id, term)}
                    >
                      {term}
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
          ))}
          <footer className="h3-review-actions">
            <Button
              variant="outline"
              disabled={readOnly || busy || !value.trim()}
              onClick={onRegenerate}
            >
              <Icon name="sparkles" size={16} />
              重新生成（覆盖，可撤销）
            </Button>
            <Button variant="quiet" onClick={onFocusEditor}>
              在编辑框里手动改
            </Button>
            <span className="h3-review-tip">
              确认无误后点右下角「生成视频」，走现有报价与提交流程。
            </span>
          </footer>
        </>
      )}
    </section>
  );
}

function PromptStructureCheck({ value }: { value: string }) {
  const shots = value.match(/\[Shot \d+\]/g)?.length ?? 0;
  return (
    <section className="h3-prompt-review is-plain" aria-label="结构自检">
      <header className="h3-review-head">
        <strong>结构自检</strong>
        <span className="h3-review-status">
          ✓ 已识别为六段式{shots ? ` · ${shots} 个镜头` : ""}
        </span>
      </header>
      <p className="h3-review-note">
        这段提示词由你编写或从提示词库导入，素材编号会在提交时由服务端校验。点「AI
        优化」只改文风与措辞，不改六段结构、素材编号与引用规则；如果素材有增减，
        请重新生成以免编号错位。
      </p>
    </section>
  );
}

type Props = {
  value: string;
  onChange: (value: string) => void;
  context: PromptGenerationContext;
  scope: string;
  label?: string;
  placeholder?: string;
  readOnly?: boolean;
  optimizationDisabled?: boolean;
  optimizationActionLabel?: string;
  rows?: number;
  toolbarStart?: ReactNode;
  showToolbarLabel?: boolean;
  toolbarLabel?: ReactNode;
  /** 核对区素材文件名：asset_id → 名称。 */
  assetNames?: Record<string, string>;
  /** 核对区里改音频用途：写回草稿，重新生成时生效。 */
  onPurposeChange?: (assetId: string, purpose: string) => void;
  /** 父组件据此在生成期间禁用提交按钮。 */
  onOptimizationBusyChange?: (busy: boolean) => void;
  /** 递增这个信号 = 请编辑器直接发起一次生成（用于素材变化后的直达按钮）。 */
  runSignal?: number;
};

export function PromptEditor({
  value,
  onChange,
  context,
  scope,
  label = "提示词",
  placeholder,
  readOnly = false,
  optimizationDisabled = false,
  optimizationActionLabel = "AI 优化提示词",
  rows = 8,
  toolbarStart,
  showToolbarLabel = false,
  toolbarLabel = "画面描述",
  assetNames,
  onPurposeChange,
  onOptimizationBusyChange,
  runSignal,
}: Props) {
  const optimization = usePromptOptimization(value, context, onChange, scope);
  const textarea = useRef<HTMLTextAreaElement | null>(null);
  const count = Array.from(value).length;
  const busyCallback = useRef(onOptimizationBusyChange);
  busyCallback.current = onOptimizationBusyChange;
  useEffect(() => {
    busyCallback.current?.(optimization.busy);
  }, [optimization.busy]);
  const runRef = useRef(optimization.run);
  runRef.current = optimization.run;
  const runSignalSeen = useRef(runSignal);
  useEffect(() => {
    if (runSignal === undefined || runSignal === runSignalSeen.current) return;
    runSignalSeen.current = runSignal;
    void runRef.current();
  }, [runSignal]);
  const referenceStructured =
    context.route === "reference" && hasRef2vaStructure(value);
  const review = optimization.review;
  const reviewFilled = Boolean(
    review &&
      (review.assumptions.length ||
        review.referencePlan.length ||
        review.needsConfirmation.length),
  );
  return (
    <div className="h3-prompt-editor">
      <div className="h3-prompt-tools">
        {showToolbarLabel && (
          <span className="h3-prompt-label">{toolbarLabel}</span>
        )}
        {toolbarStart}
        {optimization.canUndo && !readOnly && (
          <button type="button" onClick={optimization.undo}>
            撤销
          </button>
        )}
        <button
          type="button"
          aria-label="AI 优化提示词"
          title="按当前模式优化提示词"
          aria-busy={optimization.busy}
          disabled={
            readOnly ||
            optimizationDisabled ||
            optimization.busy ||
            !value.trim() ||
            count > 7000
          }
          onClick={() => void optimization.run()}
        >
          <Icon name={optimization.busy ? "refresh" : "sparkles"} size={16} />
          <span>
            {optimization.busy ? "正在优化…" : optimizationActionLabel}
          </span>
        </button>
      </div>
      {optimization.message && <p role="status">{optimization.message}</p>}
      <textarea
        ref={textarea}
        aria-label={label}
        className="creation-textarea"
        value={value}
        rows={rows * 2}
        readOnly={readOnly}
        disabled={readOnly}
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
      />
      <small>{count}/7000 字</small>
      {count > 7000 && <p role="alert">提示词超过 7000 字，请精简后提交。</p>}
      {review && reviewFilled ? (
        <PromptReview
          value={value}
          review={review}
          referenceStructured={referenceStructured}
          actionLabel={optimizationActionLabel}
          assetNames={assetNames}
          onPurposeChange={onPurposeChange}
          readOnly={readOnly}
          busy={optimization.busy}
          onRegenerate={() => void optimization.run()}
          onFocusEditor={() => textarea.current?.focus()}
        />
      ) : referenceStructured ? (
        <PromptStructureCheck value={value} />
      ) : null}
      {optimization.pending && (
        <details>
          <summary>查看基于旧内容的优化结果</summary>
          <pre>{optimization.pending.text}</pre>
          <button
            type="button"
            disabled={readOnly}
            onClick={optimization.applyPending}
          >
            应用此结果
          </button>
        </details>
      )}
    </div>
  );
}
