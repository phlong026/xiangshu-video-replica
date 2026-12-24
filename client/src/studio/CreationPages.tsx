import {
  type ReactNode,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import {
  type AnalysisTask,
  type AnalysisVersion,
  analysisFailureReference,
  type CharacterReferenceSelection,
  cancelAnalysisTask,
  capturePromptSession,
  customerVisibleErrorMessage,
  DIRECT_RESULT_RETENTION_HINT,
  deleteStudioSavedScript,
  fetchAnalysisVersionById,
  fetchAnalysisVersions,
  fetchDisplaySetting,
  fetchViralCopyExtractions,
  type GenerationRatio,
  type GenerationVersionState,
  getAnalysisTask,
  getAssetDownloadUrl,
  getLatestGenerationPrompt,
  getLatestProjectAnalysis,
  getLatestProjectShotCards,
  getLatestScriptRewriteTask,
  getLatestScriptVersion,
  getMaterialBatchPreviews,
  getProject,
  getScriptRewriteTask,
  type H3Mode,
  type IndependentCapabilities,
  listReplicaPipelines,
  listUserSavedPrompts,
  type Project,
  type ProjectMainCharacter,
  readAnalysisPayload,
  readFirstFrameSelectionPayload,
  readShotConsistencyIssues,
  readSourceFrameCandidates,
  readSourceReview,
  resolveMaterials,
  rewriteProjectScript,
  type SavedPromptItem,
  type ScriptRewriteTask,
  ScriptRewriteTaskError,
  type ShotCard,
  type ShotCardPayload,
  type ShotConsistencyIssue,
  type SourceReview,
  saveGenerationPrompt,
  saveShotCards,
  selectCharacterReferences,
  startVideoAnalysis,
  type ViralCopyExtractionRecord,
  waitForAnalysisTask,
  waitForScriptRewriteTask,
} from "../api";
import { CharacterSelection } from "../CharacterSelection";
import { FirstFrameSelection } from "../FirstFrameSelection";
import { isInsufficientCredits } from "../insufficientCredits";
import {
  isOpeningFrame,
  type OpeningShotWindow,
  openingShotWindow,
} from "../openingFrame";
import {
  formatShotCardsForClipboard,
  promptTextFromShotTableClipboard,
  ShotCardEditor,
} from "../ShotCardEditor";
import { SourceFrameSelection } from "../SourceFrameSelection";
import { SourceReviewNotice } from "../SourceReviewNotice";
import {
  pendingShotConsistencyIssues,
  repairShotConsistencyConflicts,
} from "../shotFacts";
import { persistViralDetailUrl } from "./CopyExtractionControls";
import { CreationNavigation } from "./CreationNavigation";
import { useStudio } from "./context";
import { useCopyExtractionProgress } from "./copyExtractionProgress";
import {
  fallbackCopyTitle,
  loadDraftMaterials,
  loadSavedScriptList,
  readAudioDuration,
  readVideoDuration,
  readVideoFirstFrame,
  uploadReferenceAudioMaterial,
  uploadVideoMaterial,
  uploadWorkbenchSourceVideo,
} from "./live";
import {
  type FinalReplicaSnapshot,
  PromptEditor,
  ReplicaFinalPromptControls,
  type ReplicaPreflightCheck,
  ReplicaPreflightChecklist,
  replicaInputKey,
} from "./PromptEditor";
import { projectSourceAssetId } from "./projectSource";
import { anchorReplicaPromptToFirstFrame } from "./promptIdentity";
import { ReplicaNarration } from "./ReplicaPreparation";
import {
  clearReferencePreview,
  markReferencePreviewsLoading,
  mergeReferencePreviews,
  type ReferencePreviewMap,
  referencePreviewAssetId,
  referencePreviewEntries,
  referencePreviewTargets,
  referencePreviewView,
  releaseReferencePreviews,
} from "./referenceMaterialPreview";
import { hasRef2vaStructure } from "./referencePrompt";
import { StudioResultPreview } from "./StudioResultPreview";
import {
  clearScriptRewriteIdempotencyKey,
  resolvePendingRewrite,
  type ScriptRewriteScope,
  scriptRewriteIdempotencyKey,
  shouldClearScriptRewriteIdempotencyKey,
} from "./scriptRewrite";
import {
  createDraft,
  DEFAULT_MAX_REFERENCE_AUDIOS,
  DEFAULT_MAX_REFERENCE_IMAGES,
  DEFAULT_MAX_REFERENCE_VIDEOS,
  hasCopyResult,
  MAX_REFERENCE_MEDIA_SECONDS,
  MIN_REFERENCE_MEDIA_SECONDS,
  mergeStudioAssets,
  resolveSubmittedRatio,
  resolveVideoMode,
  validateReferences,
} from "./state";
import { cancelledTaskCreditsNote, failedTaskCreditsNote } from "./taskCredits";
import { taskHasDeliverable } from "./taskResults";
import type {
  AssetKind,
  StudioAsset,
  StudioDraft,
  StudioPerson,
  StudioScript,
  StudioTask,
  StudioVideo,
} from "./types";
import {
  Button,
  Empty,
  Field,
  Hint,
  Icon,
  Media,
  Panel,
  StudioDialog,
  Tabs,
} from "./ui";
import { type MediaRowStyle, useMediaRowFit } from "./useMediaRowFit";
import { readAppliedOptimization } from "./usePromptOptimization";
import "./creation.css";
import { OralJourney } from "./OralJourney";

function findAsset(assets: StudioAsset[], id?: string) {
  return id ? assets.find((asset) => asset.id === id) : undefined;
}

async function getProjectAnalysisOrNull(
  projectId: string,
): Promise<AnalysisVersion | null> {
  try {
    return await getLatestProjectAnalysis(projectId);
  } catch (cause: unknown) {
    const error = cause as { code?: string; status?: number };
    if (error.status === 404 && error.code === "ANALYSIS_NOT_FOUND")
      return null;
    throw cause;
  }
}

async function getAnalysisVersionOrNull(
  analysisId: string,
): Promise<AnalysisVersion | null> {
  try {
    return await fetchAnalysisVersionById(analysisId);
  } catch (cause: unknown) {
    const error = cause as { code?: string; status?: number };
    if (error.status === 404 && error.code === "ANALYSIS_NOT_FOUND")
      return null;
    throw cause;
  }
}

// S14（恢复容错）：历史接口局部失败时的降级空态，语义等同「该项目尚无该版本」。
const EMPTY_GENERATION_VERSION_STATE: GenerationVersionState = {
  stale: false,
  stale_reasons: [],
  version: null,
};

// S10（本地预检）：参考视频的硬性门槛，与 server/app/media.py 同源
// （MAX_UPLOAD_BYTES = 200MB，MIN/MAX_DURATION_SECONDS = 4.0 / 30.0，
// DURATION_ROUNDING_TOLERANCE_SECONDS = 0.1）。超限文件不必整段上传完、
// 等服务端 ffprobe 才拒绝；取整容差同样对齐，本地预检不比服务端更严。
const MAX_REPLICA_SOURCE_BYTES = 200 * 1024 * 1024;
const MIN_REPLICA_SOURCE_SECONDS = 4;
const MAX_REPLICA_SOURCE_SECONDS = 30;
const REPLICA_DURATION_TOLERANCE_SECONDS = 0.1;

// 改写原文上限（M5，与 POST /script-rewrite 的 422 校验、worker 复核同源）。
// 提取无时长上限、改写限 20000 字符——原文面板必须把上限显式标出来，
// 否则超长转写稿只会在生成按钮旁看到一个没有上下文的「不能超过 20000 字符」。
const COPY_SOURCE_TEXT_LIMIT = 20000;

// 清空页面与云端取消是两件事；只有服务端明确返回取消终态才可告知已取消。
async function cancelPreviousAnalysisTask(taskId: string): Promise<string> {
  try {
    const task = await cancelAnalysisTask(taskId);
    if (task?.error_code === "ANALYSIS_TASK_CANCELLED") {
      return "云端已确认取消旧拆解任务；积分以账单记录为准。";
    }
    if (task?.status === "SUCCEEDED") {
      return "旧拆解任务已完成，未取消；可在原项目查看成果，费用以账单记录为准。";
    }
    if (task?.status === "FAILED") {
      return "旧拆解任务已失败结束，并非本次取消；费用以账单记录为准。";
    }
    return "尚未确认取消，旧拆解任务可能仍在进行；请回原项目核对任务和账单。";
  } catch {
    return "取消结果未确认，旧拆解任务可能仍在进行；页面重置不代表取消或退回积分，请回原项目核对任务和账单。";
  }
}

// S13（画幅对齐）：复刻页没有画幅控件，draft.ratio 若不跟随真实输出画幅，
// 最终提示词编译与 AI 优化上下文就会停在 createDraft 的内置默认 9:16 上，
// 而首帧默认「跟随原视频」——源视频是横屏时两边直接对不上。媒体上报的
// 真实宽高比在这里归一到最近的受支持画幅。取对数距离：1.78 到 2.33 与
// 0.56 的差距按比例衡量，跨横竖比较不失真。
const SOURCE_RATIO_OPTIONS: ReadonlyArray<{
  ratio: GenerationRatio;
  aspect: number;
}> = [
  { ratio: "21:9", aspect: 21 / 9 },
  { ratio: "16:9", aspect: 16 / 9 },
  { ratio: "4:3", aspect: 4 / 3 },
  { ratio: "1:1", aspect: 1 },
  { ratio: "3:4", aspect: 3 / 4 },
  { ratio: "9:16", aspect: 9 / 16 },
];

function nearestSourceRatio(aspect: number): GenerationRatio {
  if (!Number.isFinite(aspect) || aspect <= 0) return "9:16";
  let best: GenerationRatio = "9:16";
  let bestDistance = Number.POSITIVE_INFINITY;
  for (const option of SOURCE_RATIO_OPTIONS) {
    const distance = Math.abs(Math.log(aspect / option.aspect));
    if (distance < bestDistance) {
      bestDistance = distance;
      best = option.ratio;
    }
  }
  return best;
}

/** 提取记录元信息里展示的视频 ID：平台 ID 常是 19 位长数字，全量展示会把
 * 元信息行顶爆，中间省略成 `770610…9675` 只保留可辨认的头尾。 */
function shortVideoId(videoId: string): string {
  return videoId.length > 14
    ? `${videoId.slice(0, 6)}…${videoId.slice(-4)}`
    : videoId;
}

/** 提取记录标题：平台视频标题为空（缓存未带标题）时退回正文首行，
 * 再退回「平台 · 短 ID」——不再把裸长数字当标题展示。 */
function extractionDisplayTitle(record: ViralCopyExtractionRecord): string {
  if (record.title) return record.title;
  return fallbackCopyTitle(
    record.text,
    `${record.platform} · ${shortVideoId(record.videoId)}`,
  );
}

function findSource(
  assets: StudioAsset[],
  videos: StudioVideo[],
  id?: string,
): StudioAsset | undefined {
  const asset = findAsset(assets, id);
  if (asset) return asset;
  const video = id ? videos.find((item) => item.id === id) : undefined;
  return video
    ? {
        id: video.id,
        name: video.title,
        kind: "video",
        poster: video.poster,
        duration: video.duration,
        group: video.category,
        source: video.platform,
        saved: true,
      }
    : undefined;
}

function activePerson(
  people: StudioPerson[],
  selectedId?: string,
): StudioPerson | undefined {
  return selectedId
    ? people.find((person) => person.id === selectedId)
    : undefined;
}

function SourceStrip({
  source,
  title,
}: {
  source?: StudioAsset;
  title?: string;
}) {
  return (
    <div className="creation-source-strip">
      <span className="creation-status-dot" />
      <span>
        来源：
        {title ??
          (source ? `${source.name} · ${source.source}` : "尚未选择来源视频")}
      </span>
    </div>
  );
}

/**
 * 场景形象行的媒体基准高度：默认基准（clamp(240px, 34dvh, 360px)）只有
 * 240~360px，两栏媒体框都偏小。该行抬到 480px——两栏媒体框统一按参考视频
 * 画幅取形状，列宽不够时由 max-height 反推收窄（见 .media-row .media-frame）。
 */
const SCENE_ROW_MIN_HEIGHT = 480;

/**
 * 媒体行：左右两栏的媒体框等高（底部对齐）由 useMediaRowFit 迭代测量保证。
 * 必须独立成组件——hook 不能在循环或条件中调用，每行需各持一个实例。
 */
function ReplicaMediaRow({
  ratio,
  minHeight,
  className,
  children,
}: {
  ratio: number;
  /** 覆盖媒体基准高度（默认 clamp(240px, 34dvh, 360px)）。场景形象行需要更大的
   *  基准来放大小比例素材的显示尺寸。 */
  minHeight?: number;
  /** 追加到 .media-row 的修饰类（如 media-row--scene 用于右列限宽）。 */
  className?: string;
  children: ReactNode;
}) {
  const { rowRef, rowStyle } = useMediaRowFit({ ratio, minHeight });
  return (
    <div
      className={className ? `media-row ${className}` : "media-row"}
      ref={rowRef}
      style={rowStyle}
    >
      {children}
    </div>
  );
}

/**
 * 面板级比例覆盖：两栏媒体框都显式钉成参考视频画幅。场景图与首帧的素材比例
 * 并不相同（竖长场景图 vs 9:16 首帧），跟随素材自身比例会把两栏拉成不同形状。
 */
function panelRatioStyle(ratio: number): MediaRowStyle {
  return { "--row-ratio": `${ratio}` };
}

function ControlGroup({
  label,
  children,
}: {
  label: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="studio-field">
      <span>{label}</span>
      {children}
    </div>
  );
}

function copyProfile(person?: StudioPerson) {
  if (!person) return "";
  return JSON.stringify({
    display_name: person.name.trim(),
    role: person.role.trim(),
    service_scope: person.scope.trim(),
    target_audience: person.audience.trim(),
    expression_style: person.expression.trim(),
    audience_needs: person.audience_needs?.trim() ?? "",
    factual_background: person.factual_background?.trim() ?? "",
    sample_script: person.sample_script?.trim() ?? "",
    forbidden_claims: person.forbidden_claims?.trim() ?? "",
  });
}
function taskProfileMatches(task: ScriptRewriteTask, fingerprint: string) {
  if (!task.identity_id) return !fingerprint;
  const snapshot = task.ip_profile_snapshot;
  if (!snapshot || !fingerprint) return false;
  const expected = JSON.parse(fingerprint) as Record<string, string>;
  return Object.entries(expected).every(
    ([key, value]) =>
      ((snapshot as unknown as Record<string, unknown>)[key] ?? "") === value,
  );
}
function pendingRewriteStorageKey(accountId: string) {
  return `studio:pending-copy:${accountId}`;
}
function readPendingRewrite(accountId: string): StudioDraft["pendingRewrite"] {
  try {
    const value = JSON.parse(
      sessionStorage.getItem(pendingRewriteStorageKey(accountId)) ?? "null",
    );
    return value &&
      typeof value.scopeKey === "string" &&
      typeof value.resultText === "string"
      ? value
      : undefined;
  } catch {
    return undefined;
  }
}
function storePendingRewrite(
  accountId: string,
  value: StudioDraft["pendingRewrite"],
) {
  try {
    if (value)
      sessionStorage.setItem(
        pendingRewriteStorageKey(accountId),
        JSON.stringify(value),
      );
    else sessionStorage.removeItem(pendingRewriteStorageKey(accountId));
  } catch {
    /* Cloud draft still persists recovery metadata. */
  }
}
function copySource(draft: StudioDraft) {
  return (
    draft.script.original || (draft.script.resultKind ? "" : draft.script.text)
  ).trim();
}
function copyInstructions(draft: StudioDraft) {
  return [
    draft.rewriteLength && draft.rewriteLength !== "original"
      ? `目标约 ${draft.rewriteLength === "custom" ? (draft.rewriteWordCount ?? "") : draft.rewriteLength} 字。`
      : "",
    draft.rewriteInstructions?.trim() ?? "",
  ]
    .filter(Boolean)
    .join("\n");
}

/** 转写通常一到两分钟：进度按已耗时估算（约 95 秒走到 95%），封顶等待真实终态。 */
const EXTRACTION_ESTIMATE_SECONDS = 1.4;

const formatExtractionElapsed = (totalSeconds: number) =>
  totalSeconds < 60
    ? `${totalSeconds} 秒`
    : `${Math.floor(totalSeconds / 60)} 分 ${totalSeconds % 60} 秒`;

export function CopyPage() {
  const {
    state,
    data,
    patchDraft,
    navigate,
    saveDraft,
    confirmFinalDraft,
    openPicker,
    patchState,
    notify,
    review,
    user,
    draftSaveStatus,
  } = useStudio();
  const readOnly = user.role === "auditor";
  const method = state.draft.rewriteMethod ?? "ip";
  const hasResult = hasCopyResult(state.draft.script);
  const extraction = useCopyExtractionProgress();
  const [extractionNow, setExtractionNow] = useState(() => Date.now());
  useEffect(() => {
    if (!extraction.active) return;
    setExtractionNow(Date.now());
    const timer = window.setInterval(() => setExtractionNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [extraction.active]);
  const extractionSeconds = extraction.active
    ? Math.max(0, Math.round((extractionNow - extraction.startedAt) / 1000))
    : 0;
  const extractionPercent = Math.min(
    95,
    Math.round(extractionSeconds / EXTRACTION_ESTIMATE_SECONDS),
  );
  const profileFingerprint =
    method === "custom"
      ? ""
      : copyProfile(data.people.find((item) => item.id === state.draft.ipId));
  const [rewriteError, setRewriteError] = useState("");
  const [tab, setTab] = useState<"rewrite" | "saved" | "history">("rewrite");
  const [extractions, setExtractions] = useState<
    ViralCopyExtractionRecord[] | null
  >(null);
  const [extractionsLoading, setExtractionsLoading] = useState(false);
  const [extractionsError, setExtractionsError] = useState("");
  const [rewriting, setRewriting] = useState(false);
  const [candidate, setCandidate] = useState(state.draft.rewriteCandidate);
  const [savedLoading, setSavedLoading] = useState(false);
  const [savedError, setSavedError] = useState("");
  // 「打开查看」弹窗：列表里只露预览，全文进弹层（用户要求两列表都可查看）。
  const [viewingScript, setViewingScript] = useState<StudioScript | null>(null);
  const [viewingExtraction, setViewingExtraction] =
    useState<ViralCopyExtractionRecord | null>(null);
  const savedOperation = useRef(0);
  const current = useRef({ state, patchDraft, patchState, notify });
  current.current = { state, patchDraft, patchState, notify };
  const rewritePendingRef = useRef(false);
  const rewriteOperationRef = useRef(0);
  const scopeGenerationRef = useRef(0);
  const currentRef = useRef({ state, patchDraft, notify });
  currentRef.current = { state, patchDraft, notify };
  const rewriteScopeKey = JSON.stringify([
    user.id,
    state.draft.id,
    state.draft.projectId,
    state.draft.sourceId,
    state.draft.sourceAssetId,
    state.draft.ipId,
    state.draft.script.id,
    copySource(state.draft),
    method,
    copyInstructions(state.draft),
    profileFingerprint,
  ]);
  const activeScopeRef = useRef({ key: rewriteScopeKey, generation: 0 });
  if (activeScopeRef.current.key !== rewriteScopeKey) {
    activeScopeRef.current = {
      key: rewriteScopeKey,
      generation: ++scopeGenerationRef.current,
    };
  }
  const activeScope = activeScopeRef.current;

  const finishRewrite = useCallback(
    async (
      task: ScriptRewriteTask,
      expectedScope: { key: string; generation: number },
      operation: number,
      requestScope: ScriptRewriteScope,
      idempotencyKey: string,
    ) => {
      try {
        const completed =
          task.status === "PENDING" || task.status === "RUNNING"
            ? await waitForScriptRewriteTask(task.id)
            : task;
        if (
          rewriteOperationRef.current !== operation ||
          activeScopeRef.current !== expectedScope
        )
          return;
        const current = currentRef.current.state.draft;
        const rewritten = completed.result?.rewritten_text?.trim();
        // 结果归属只认本次请求发出去的那份参数：提取文案（爆款链接、只上传音轨）
        // 的项目没有参考视频，提交时本就不带来源 ID，而草稿里的展示来源是音轨
        // 资产或爆款视频 ID。拿草稿来源比对会把成功结果误判成「未返回完整正文」。
        if (
          completed.status !== "SUCCEEDED" ||
          completed.project_id !== requestScope.projectId ||
          completed.identity_id !== (requestScope.identityId || null) ||
          // 后端对纯文本二创回 null，与前端 undefined 语义对齐后再比对。
          (completed.source_asset_id ?? undefined) !==
            requestScope.sourceAssetId ||
          completed.source_text !== requestScope.text ||
          (completed.instructions ?? "") !==
            (requestScope.instructions ?? "") ||
          !taskProfileMatches(
            completed,
            requestScope.profileFingerprint ?? "",
          ) ||
          !rewritten
        )
          throw completed.status === "FAILED" ||
            completed.status === "SUBMISSION_UNCERTAIN"
            ? new ScriptRewriteTaskError(completed)
            : new Error(
                completed.error_message || "改写未返回完整正文，请重试。",
              );
        clearScriptRewriteIdempotencyKey(requestScope, idempotencyKey);
        storePendingRewrite(requestScope.accountId, undefined);
        if (current.script.text !== requestScope.resultText) {
          // 改写期间用户手改了正文：保留人工稿，结果转候选待显式应用。
          const scopedCandidate = {
            scopeKey: expectedScope.key,
            text: rewritten,
          };
          setCandidate(scopedCandidate);
          currentRef.current.patchDraft({
            pendingRewrite: undefined,
            rewriteCandidate: scopedCandidate,
          });
          currentRef.current.notify(
            "改写已完成，当前正文保持不变；可对照后应用候选稿。",
          );
          return;
        }
        currentRef.current.patchDraft({
          pendingRewrite: undefined,
          rewriteCandidate: undefined,
          script: {
            ...current.script,
            text: rewritten,
            confirmed: false,
            resultKind: "rewritten",
            rewriteTaskId: completed.id,
          },
          scriptEdited: true,
        });
        currentRef.current.notify("改写已完成，请核对并保存当前版本。");
      } catch (cause) {
        if (shouldClearScriptRewriteIdempotencyKey(cause)) {
          clearScriptRewriteIdempotencyKey(requestScope, idempotencyKey);
          if (
            rewriteOperationRef.current === operation &&
            activeScopeRef.current === expectedScope
          ) {
            storePendingRewrite(requestScope.accountId, undefined);
            currentRef.current.patchDraft({ pendingRewrite: undefined });
          }
        }
        if (
          rewriteOperationRef.current === operation &&
          activeScopeRef.current === expectedScope
        ) {
          const message = customerVisibleErrorMessage(
            cause,
            "文案改写失败，请重试。",
          );
          setRewriteError(message);
          currentRef.current.notify(message);
        }
      } finally {
        if (
          rewriteOperationRef.current === operation &&
          activeScopeRef.current === expectedScope
        ) {
          rewritePendingRef.current = false;
          setRewriting(false);
        }
      }
    },
    [],
  );

  useEffect(() => {
    const operation = ++rewriteOperationRef.current;
    rewritePendingRef.current = false;
    setRewriting(false);
    const draft = currentRef.current.state.draft;
    setCandidate(
      draft.rewriteCandidate?.scopeKey === activeScope.key
        ? draft.rewriteCandidate
        : undefined,
    );
    setRewriteError("");
    const localPending = readPendingRewrite(user.id);
    const recoverPending = resolvePendingRewrite(
      activeScope.key,
      draft.pendingRewrite,
      localPending,
    );
    if (localPending && localPending.scopeKey !== activeScope.key)
      storePendingRewrite(user.id, undefined);
    if (
      !review &&
      user.role !== "auditor" &&
      draft.projectId &&
      (draft.rewriteMethod === "custom" || draft.ipId) &&
      copySource(draft) &&
      (!recoverPending || recoverPending.taskId) &&
      (recoverPending || !hasCopyResult(draft.script))
    ) {
      // 来源视频 ID 只信当前项目记录，不信任草稿残留（跨项目切换可能带着
      // 旧项目的素材 ID）；解析文案路径项目本就没有来源视频 → undefined。
      const sourceAssetId =
        data.projects.find((item) => item.id === draft.projectId)
          ?.reference_asset_id ?? undefined;
      const requestScope: ScriptRewriteScope = {
        accountId: user.id,
        projectId: draft.projectId,
        sourceAssetId,
        identityId: draft.rewriteMethod === "custom" ? "" : (draft.ipId ?? ""),
        scriptId: draft.script.id,
        scriptVersion: draft.script.version,
        text: copySource(draft),
        instructions: copyInstructions(draft),
        resultText: recoverPending?.resultText ?? draft.script.text,
        profileFingerprint,
      };
      const idempotencyKey = scriptRewriteIdempotencyKey(requestScope);
      void (
        recoverPending?.taskId
          ? getScriptRewriteTask(recoverPending.taskId)
          : getLatestScriptRewriteTask(
              draft.projectId,
              draft.rewriteMethod === "custom" ? null : draft.ipId,
              sourceAssetId,
            )
      )
        .then((task) => {
          if (
            rewriteOperationRef.current !== operation ||
            activeScopeRef.current !== activeScope ||
            !task ||
            (task.source_asset_id ?? undefined) !== sourceAssetId ||
            task.source_text !== copySource(draft) ||
            (task.instructions ?? "") !== copyInstructions(draft) ||
            !taskProfileMatches(task, profileFingerprint) ||
            task.id === draft.script.rewriteTaskId
          )
            return;
          rewritePendingRef.current = true;
          setRewriting(true);
          void finishRewrite(
            task,
            activeScope,
            operation,
            requestScope,
            idempotencyKey,
          );
        })
        .catch((cause) => {
          if (
            rewriteOperationRef.current === operation &&
            activeScopeRef.current === activeScope
          )
            currentRef.current.notify(
              customerVisibleErrorMessage(
                cause,
                "读取上次改写任务失败，可直接重新提交。",
              ),
            );
        });
    }
    return () => {
      rewriteOperationRef.current += 1;
    };
  }, [
    activeScope,
    data.projects,
    finishRewrite,
    review,
    user.id,
    user.role,
    profileFingerprint,
  ]);

  const refreshSaved = useCallback(async () => {
    const operation = ++savedOperation.current;
    setSavedLoading(true);
    setSavedError("");
    try {
      const scripts = await loadSavedScriptList();
      if (savedOperation.current === operation)
        current.current.patchState({ savedScripts: scripts });
    } catch (cause) {
      if (savedOperation.current === operation)
        setSavedError(
          customerVisibleErrorMessage(cause, "读取文案失败，请重试。"),
        );
    } finally {
      if (savedOperation.current === operation) setSavedLoading(false);
    }
  }, []);
  useEffect(() => {
    if (tab === "saved" && !review) void refreshSaved();
    return () => {
      savedOperation.current += 1;
    };
  }, [tab, review, refreshSaved]);
  const refreshExtractions = useCallback(() => {
    if (review) return;
    setExtractionsLoading(true);
    setExtractionsError("");
    fetchViralCopyExtractions()
      .then((page) => setExtractions(page.items))
      .catch((cause: unknown) =>
        setExtractionsError(
          customerVisibleErrorMessage(cause, "读取提取记录失败，请稍后重试。"),
        ),
      )
      .finally(() => setExtractionsLoading(false));
  }, [review]);
  useEffect(() => {
    // 每次进入页签都拉一次：提取记录是行为流水，不是可长期缓存的清单。
    if (tab === "history" && !review) refreshExtractions();
  }, [tab, review, refreshExtractions]);
  const reuseExtraction = (record: ViralCopyExtractionRecord) => {
    // 正文随本人任务直出后恒可复用（不再有「缓存归档正文过期」）；
    // text 的 null 只是旧 schema 兼容位，空值按无正文兜底。
    if (readOnly || !record.text?.trim()) return;
    const currentScript = state.draft.script;
    patchDraft({
      scriptEdited: true,
      script: {
        ...currentScript,
        text: record.text,
        resultKind: hasCopyResult(currentScript) ? "manual" : "extracted",
        confirmed: false,
      },
    });
    notify("已复用提取文案，请核对后确认终稿。");
    setTab("rewrite");
  };

  const projectId = state.draft.projectId;
  const customWordCountInvalid =
    state.draft.rewriteLength === "custom" &&
    (!Number.isInteger(state.draft.rewriteWordCount) ||
      (state.draft.rewriteWordCount ?? 0) < 1 ||
      (state.draft.rewriteWordCount ?? 0) > 5000);
  const rewriteUnavailableReason = customWordCountInvalid
    ? "请输入1至5000之间的整数文案字数。"
    : review
      ? "审核示例不调用业务接口。"
      : readOnly
        ? "当前账号为只读权限，不能改写文案。"
        : !projectId
          ? ""
          : method === "ip" && !state.draft.ipId
            ? "请先选择参与二创的人物 IP。"
            : !copySource(state.draft)
              ? "请先提取待改写正文。"
              : copySource(state.draft).length > COPY_SOURCE_TEXT_LIMIT
                ? "待改写正文不能超过 20000 字符。"
                : copyInstructions(state.draft).length > 2000
                  ? "本次改写要求不能超过 2000 字符。"
                  : method === "custom" &&
                      !state.draft.rewriteInstructions?.trim()
                    ? "请填写本次改写要求，或选择一个快捷要求。"
                    : "";

  const rewriteDisabled =
    !projectId || Boolean(rewriteUnavailableReason) || rewriting;
  const rewrite = async () => {
    if (rewriteDisabled || rewritePendingRef.current) return;
    const draft = state.draft;
    const identityId = method === "custom" ? undefined : draft.ipId;
    // 来源视频 ID 只信当前项目记录：草稿可能残留旧项目的素材（跨项目切换），
    // 解析文案路径项目本就没有来源视频 → undefined，走纯文本二创。
    const sourceAssetId =
      data.projects.find((item) => item.id === projectId)?.reference_asset_id ??
      undefined;
    const operation = ++rewriteOperationRef.current;
    const expectedScope = activeScopeRef.current;
    const retryPending = resolvePendingRewrite(
      expectedScope.key,
      draft.pendingRewrite,
      readPendingRewrite(user.id),
    );
    const requestScope: ScriptRewriteScope = {
      accountId: user.id,
      projectId,
      sourceAssetId,
      identityId: identityId ?? "",
      scriptId: draft.script.id,
      scriptVersion: draft.script.version,
      text: copySource(draft),
      instructions: copyInstructions(draft),
      resultText: retryPending?.resultText ?? draft.script.text,
      profileFingerprint,
    };
    const idempotencyKey =
      retryPending?.requestKey ?? scriptRewriteIdempotencyKey(requestScope);
    const pending = {
      scopeKey: expectedScope.key,
      resultText: requestScope.resultText ?? draft.script.text,
      requestKey: idempotencyKey,
      startedAt: retryPending?.startedAt ?? Date.now(),
    };
    storePendingRewrite(user.id, pending);
    patchDraft({ pendingRewrite: pending, rewriteCandidate: undefined });
    rewritePendingRef.current = true;
    setRewriteError("");
    setCandidate(undefined);
    setRewriting(true);
    try {
      const task = await rewriteProjectScript(
        projectId,
        copySource(draft),
        identityId,
        sourceAssetId,
        idempotencyKey,
        copyInstructions(draft),
      );
      if (
        rewriteOperationRef.current !== operation ||
        activeScopeRef.current !== expectedScope
      )
        return;
      const acceptedPending = { ...pending, taskId: task.id };
      storePendingRewrite(user.id, acceptedPending);
      currentRef.current.patchDraft({ pendingRewrite: acceptedPending });
      await finishRewrite(
        task,
        expectedScope,
        operation,
        requestScope,
        idempotencyKey,
      );
    } catch (cause) {
      if (shouldClearScriptRewriteIdempotencyKey(cause)) {
        clearScriptRewriteIdempotencyKey(requestScope, idempotencyKey);
        if (activeScopeRef.current === expectedScope) {
          storePendingRewrite(user.id, undefined);
          currentRef.current.patchDraft({ pendingRewrite: undefined });
        }
      }
      if (
        rewriteOperationRef.current === operation &&
        activeScopeRef.current === expectedScope
      ) {
        rewritePendingRef.current = false;
        setRewriting(false);
        const message = customerVisibleErrorMessage(
          cause,
          "提交文案改写失败，请重试。",
        );
        setRewriteError(message);
        notify(message);
      }
    }
  };
  const applySavedScript = (script: StudioScript) => {
    const project = data.projects.find(
      (item) => item.id === script.sourceProjectId,
    );
    patchDraft({
      ...createDraft(),
      projectId: script.sourceProjectId,
      ipId: script.ipId,
      sourceId: projectSourceAssetId(project),
      sourceAssetId: projectSourceAssetId(project),
      originalImageId: undefined,
      imageId: undefined,
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      tailFrameId: undefined,
      avatarId: undefined,
      voiceId: undefined,
      audioId: undefined,
      videoBatchId: undefined,
      script: { ...script, confirmed: false, resultKind: "manual" },
      scriptEdited: true,
    });
    patchState({
      selectedVideoId: undefined,
      selectedTaskId: undefined,
      selectedAssetId: undefined,
      selectedPersonId: script.ipId,
      returnTo: undefined,
    });
    setTab("rewrite");
  };
  const removeSavedScript = async (script: StudioScript) => {
    if (readOnly) return;
    // 删除不可逆且不进回收站，与内容发布页同一确认口径（window.confirm）。
    const title =
      script.title && script.title !== "未命名文案"
        ? script.title
        : fallbackCopyTitle(script.text);
    if (!window.confirm(`删除「${title}」？删除后不可恢复。`)) return;
    try {
      await deleteStudioSavedScript(script.id);
      notify("已删除该文案。");
      void refreshSaved();
    } catch (cause: unknown) {
      notify(customerVisibleErrorMessage(cause, "删除失败，请重试。"));
    }
  };
  const source = findSource(
    data.assets,
    data.videos,
    state.draft.sourceId ?? state.selectedVideoId,
  );
  const copyMedia = state.draft.copyExtractionSource;
  const originalVideo = copyMedia?.viral;
  const receipt = state.draft.copyExtractionReceipt;
  const person = activePerson(data.people, state.draft.ipId);
  const saved = state.savedScripts;
  const oralLengthExceeded =
    state.draft.script.text.length > 10000 ||
    state.draft.script.title.length > 120;

  return (
    <section className="creation-page creation-copy">
      <header className="creation-heading">
        <h1>文案工坊</h1>
        <p>核对视频原文，设置二创要求，生成后编辑定稿</p>
        {originalVideo &&
        (!state.returnTo || state.returnTo === "viral-detail") ? (
          <Button
            variant="quiet"
            onClick={() => {
              persistViralDetailUrl({
                platformKey: originalVideo.platform,
                nativeId: originalVideo.videoId,
              });
              navigate("viral-detail", {
                selectedVideoId: originalVideo.studioId,
                returnTo: originalVideo.returnTo,
              });
            }}
          >
            返回原视频
          </Button>
        ) : state.returnTo &&
          state.returnTo !== "copy" &&
          state.returnTo !== "viral-detail" ? (
          <Button
            variant="quiet"
            onClick={() =>
              navigate(state.returnTo ?? "workbench", { returnTo: undefined })
            }
          >
            返回上一步
          </Button>
        ) : null}
      </header>
      {copyMedia && (
        <SourceStrip
          title={
            originalVideo
              ? `${originalVideo.label} · ${copyMedia.title}`
              : copyMedia.title
          }
        />
      )}
      {extraction.active ? (
        <div className="creation-extraction-banner" role="status">
          <div className="creation-extraction-banner__copy">
            <strong>{extraction.detail}</strong>
            <span>
              已等待 {formatExtractionElapsed(extractionSeconds)}
              ；通常一到两分钟完成，原文会自动填入下方文本框。
            </span>
          </div>
          <div aria-hidden="true" className="creation-extraction-banner__track">
            <div
              className="creation-extraction-banner__bar"
              style={{ width: `${extractionPercent}%` }}
            />
          </div>
        </div>
      ) : null}
      {!extraction.active && state.draft.copyExtractionError && (
        <p className="viral-media-status is-error" role="alert">
          {state.draft.copyExtractionError}
        </p>
      )}
      <Tabs
        items={[
          { id: "rewrite", label: "文案改写" },
          { id: "saved", label: "我的文案" },
          { id: "history", label: "提取记录" },
        ]}
        value={tab}
        onChange={(value) => setTab(value as "rewrite" | "saved" | "history")}
      />

      {tab === "history" ? (
        <Panel className="creation-extraction-list">
          {!review ? (
            <Button
              variant="outline"
              disabled={extractionsLoading}
              onClick={() => refreshExtractions()}
            >
              刷新记录
            </Button>
          ) : null}
          {extractionsLoading ? <Hint>正在读取提取记录…</Hint> : null}
          {extractionsError ? (
            <Empty
              title={extractionsError}
              action={
                <Button onClick={() => refreshExtractions()}>重试读取</Button>
              }
            />
          ) : extractions?.length ? (
            extractions.map((record) => (
              <div
                className="creation-extraction-card"
                key={`${record.platform}:${record.videoId}`}
              >
                <div className="creation-extraction-card__head">
                  <span className="creation-extraction-card__platform">
                    {record.platform}
                  </span>
                  <strong className="creation-extraction-card__title">
                    {extractionDisplayTitle(record)}
                  </strong>
                </div>
                <p className="creation-extraction-card__preview">
                  {record.text
                    ? record.text.length > 200
                      ? `${record.text.slice(0, 200)}…`
                      : record.text
                    : "暂无正文，可重新提取。"}
                </p>
                <div className="creation-extraction-card__meta">
                  <small>
                    {record.lastExtractedAt.slice(0, 16).replace("T", " ")}
                    {record.times > 1 ? ` · 提取 ${record.times} 次` : ""}
                    {` · ${shortVideoId(record.videoId)}`}
                  </small>
                  <span className="creation-script-card__meta-actions">
                    <button
                      onClick={() => setViewingExtraction(record)}
                      type="button"
                    >
                      查看
                    </button>
                    <Button
                      variant="outline"
                      disabled={readOnly || !record.text}
                      onClick={() => reuseExtraction(record)}
                    >
                      复用到工坊
                    </Button>
                  </span>
                </div>
              </div>
            ))
          ) : !extractionsLoading ? (
            <Empty
              title="还没有提取记录"
              description="从爆款链接或爆款视频提取文案后，记录会集中显示在这里，可一键复用。"
            />
          ) : null}
        </Panel>
      ) : tab === "saved" ? (
        <Panel className="creation-saved-list">
          {!review ? (
            <Button
              variant="outline"
              disabled={savedLoading}
              onClick={() => void refreshSaved()}
            >
              刷新文案
            </Button>
          ) : null}
          {savedLoading ? <Hint>正在读取文案…</Hint> : null}
          {savedError ? (
            <Empty
              title={savedError}
              action={
                <Button onClick={() => void refreshSaved()}>
                  重试读取文案
                </Button>
              }
            />
          ) : saved.length ? (
            saved.map((script) => {
              // 老数据可能存了「未命名文案」或空标题：展示层用正文首行兜底，
              // 不再让列表被无意义的重复标题填满。
              const displayTitle =
                script.title && script.title !== "未命名文案"
                  ? script.title
                  : fallbackCopyTitle(script.text);
              const metaParts = [
                script.updatedAt
                  ? script.updatedAt.slice(0, 16).replace("T", " ")
                  : "",
                `${script.text.length} 字`,
              ].filter(Boolean);
              return (
                <div className="creation-script-card" key={script.id}>
                  <button
                    className="creation-script-card__main"
                    disabled={readOnly}
                    onClick={() => applySavedScript(script)}
                    type="button"
                  >
                    <span className="creation-script-card__head">
                      <span className="creation-script-card__title">
                        {displayTitle}
                      </span>
                      <span
                        className={`creation-script-card__badge${
                          script.confirmed
                            ? " creation-script-card__badge--confirmed"
                            : ""
                        }`}
                      >
                        {script.confirmed ? "已确认" : "草稿"}
                      </span>
                    </span>
                    {script.text ? (
                      <span className="creation-script-card__preview">
                        {script.text}
                      </span>
                    ) : null}
                  </button>
                  <div className="creation-script-card__meta">
                    <small>{metaParts.join(" · ")}</small>
                    <span className="creation-script-card__meta-actions">
                      <button
                        onClick={() => setViewingScript(script)}
                        type="button"
                      >
                        查看
                      </button>
                      <button
                        aria-label={`删除${displayTitle}`}
                        className="creation-script-card__delete"
                        disabled={readOnly}
                        type="button"
                        onClick={() => void removeSavedScript(script)}
                      >
                        删除
                      </button>
                    </span>
                  </div>
                </div>
              );
            })
          ) : !savedLoading ? (
            <Empty
              title="还没有保存的文案"
              description="保存当前稿后，文案会集中显示在这里；再次保存会更新同一篇。"
            />
          ) : null}
        </Panel>
      ) : (
        <>
          {!copyMedia && <SourceStrip source={source} />}
          {!extraction.active && receipt && !receipt.pending && (
            <p className="copy-extraction-cost">
              {receipt.reused
                ? "已复用原文，本次未扣费"
                : receipt.chargedCredits !== undefined
                  ? `本次转写实扣 ${receipt.chargedCredits} 积分`
                  : "转写已完成"}
            </p>
          )}
          <p id="copy-resize-hint" className="creation-resize-hint">
            拖动文本框右下角可调整高度
          </p>

          <div className="creation-copy-grid">
            <Panel className="creation-copy-source">
              <h2 className="creation-panel-title">
                <span className="creation-step-number">01</span>
                原文（提取自来源）
              </h2>
              {state.draft.script.original ? (
                <>
                  <textarea
                    aria-label="来源原文"
                    aria-describedby="copy-resize-hint"
                    className="creation-textarea creation-source-textarea"
                    readOnly
                    value={state.draft.script.original}
                  />
                  {/* M5：提取无时长上限、改写限 20000 字符——计数与超限提示
                      放在原文旁边，别让用户到生成按钮旁才看到拒因。 */}
                  <small aria-live="polite" className="copy-source-meta">
                    {state.draft.script.original.length} /{" "}
                    {COPY_SOURCE_TEXT_LIMIT} 字符
                    {state.draft.script.original.length > COPY_SOURCE_TEXT_LIMIT
                      ? "；超过改写上限，无法生成二创文案，请精简原文后重试。"
                      : ""}
                  </small>
                </>
              ) : (
                <Empty
                  title="尚未提取文案"
                  description="可先从爆款视频或视频来源进入文案工坊。"
                  action={
                    <Button
                      variant="outline"
                      onClick={() => navigate("replica")}
                    >
                      去视频拆解
                    </Button>
                  }
                />
              )}
            </Panel>
            <Panel className="creation-copy-settings">
              <h2 className="creation-panel-title">
                <span className="creation-step-number">02</span>设置二创
              </h2>
              <fieldset
                className="copy-methods"
                disabled={readOnly || rewriting}
              >
                <legend>选择二创方式</legend>
                <label>
                  <input
                    type="radio"
                    name="copy-method"
                    checked={method === "ip"}
                    onChange={() => patchDraft({ rewriteMethod: "ip" })}
                  />
                  <strong>按人物 IP</strong>
                  <small>带入人物定位、受众和表达风格</small>
                </label>
                <label>
                  <input
                    type="radio"
                    name="copy-method"
                    checked={method === "custom"}
                    onChange={() => patchDraft({ rewriteMethod: "custom" })}
                  />
                  <strong>按要求二创</strong>
                  <small>直接描述这次想怎么改</small>
                </label>
              </fieldset>
              {method === "ip" ? (
                <div className="copy-person-summary">
                  <div>
                    <strong>
                      {person
                        ? `${person.name} · ${person.role}`
                        : "未选择人物 IP"}
                    </strong>
                    <p>
                      {person
                        ? `${person.audience} · ${person.expression}`
                        : "选择人物后自动带入已保存的 IP 档案。"}
                    </p>
                  </div>
                  <Button
                    disabled={readOnly || rewriting}
                    variant="outline"
                    onClick={() => openPicker("person")}
                  >
                    更换人物
                  </Button>
                  {person ? (
                    <Button
                      variant="quiet"
                      onClick={() =>
                        navigate("person-ip", {
                          selectedPersonId: person.id,
                          returnTo: "copy",
                        })
                      }
                    >
                      完善 IP 档案
                    </Button>
                  ) : null}
                </div>
              ) : null}
              <div className="copy-requirements">
                <label>
                  文案字数
                  <select
                    aria-label="文案字数"
                    disabled={readOnly || rewriting}
                    value={state.draft.rewriteLength ?? "original"}
                    onChange={(event) =>
                      patchDraft({
                        rewriteLength: event.target
                          .value as StudioDraft["rewriteLength"],
                      })
                    }
                  >
                    <option value="original">接近原文</option>
                    <option value="100">约100字</option>
                    <option value="200">约200字</option>
                    <option value="300">约300字</option>
                    <option value="custom">自定义字数</option>
                  </select>
                  {state.draft.rewriteLength === "custom" ? (
                    <input
                      aria-label="自定义文案字数"
                      aria-invalid={customWordCountInvalid}
                      className="creation-input"
                      type="number"
                      inputMode="numeric"
                      min={1}
                      max={5000}
                      step={1}
                      disabled={readOnly || rewriting}
                      placeholder="输入1–5000字"
                      value={state.draft.rewriteWordCount ?? ""}
                      onChange={(event) =>
                        patchDraft({
                          rewriteWordCount:
                            event.target.value === ""
                              ? undefined
                              : Number(event.target.value),
                        })
                      }
                    />
                  ) : null}
                  <small>生成字数为近似值，可在结果中调整。</small>
                </label>
                <label>
                  {method === "ip" ? "补充要求（选填）" : "本次改写要求"}
                  <textarea
                    aria-label="本次改写要求"
                    className="creation-textarea copy-instructions"
                    maxLength={1900}
                    disabled={readOnly || rewriting}
                    value={state.draft.rewriteInstructions ?? ""}
                    onChange={(event) =>
                      patchDraft({ rewriteInstructions: event.target.value })
                    }
                    placeholder="例如：面向准备回乡建房的家庭，语气朴实，先讲问题再给建议，不添加报价。"
                  />
                </label>
              </div>
              <div className="copy-quick-actions">
                {["更口语化", "精简内容", "知识讲解", "调整开头"].map(
                  (label) => (
                    <Button
                      key={label}
                      variant="outline"
                      disabled={readOnly || rewriting}
                      onClick={() =>
                        patchDraft({
                          rewriteInstructions: [
                            state.draft.rewriteInstructions?.trim(),
                            label,
                          ]
                            .filter(Boolean)
                            .join("；")
                            .slice(0, 1900),
                        })
                      }
                    >
                      {label}
                    </Button>
                  ),
                )}
              </div>
              <div className="copy-generate-row">
                <Button
                  variant="primary"
                  onClick={() => void rewrite()}
                  disabled={rewriteDisabled}
                >
                  {rewriting ? "正在生成…" : "生成二创文案"}
                </Button>
              </div>
              {rewriteUnavailableReason ? (
                <Hint>{rewriteUnavailableReason}</Hint>
              ) : projectId && !state.draft.sourceId ? (
                <Hint>纯文本二创：该文案来自解析结果，直接基于正文改写。</Hint>
              ) : null}
              {rewriteError ? <p role="alert">{rewriteError}</p> : null}
            </Panel>
            <Panel className="creation-copy-editor">
              <div className="creation-panel-title-row">
                <h2 className="creation-panel-title">
                  <span className="creation-step-number">03</span>
                  二创结果
                </h2>
                {hasResult ? (
                  <small>
                    {state.draft.script.confirmed ? "终稿" : "草稿"} V
                    {state.draft.script.version}
                  </small>
                ) : null}
              </div>
              {hasResult ? (
                <>
                  <input
                    aria-label="作品名称"
                    className="creation-input"
                    disabled={readOnly}
                    onChange={(event) =>
                      patchDraft({
                        script: {
                          ...state.draft.script,
                          title: event.target.value,
                          confirmed: false,
                        },
                      })
                    }
                    placeholder="作品名称"
                    value={state.draft.script.title}
                  />
                  <textarea
                    aria-label="二创文案"
                    aria-describedby="copy-resize-hint"
                    className="creation-textarea creation-copy-textarea"
                    disabled={readOnly}
                    onChange={(event) =>
                      patchDraft({
                        script: {
                          ...state.draft.script,
                          text: event.target.value,
                          confirmed: false,
                          resultKind: "manual",
                        },
                      })
                    }
                    placeholder="在这里编辑乡墅口播文案"
                    value={state.draft.script.text}
                  />
                  <div className="creation-saved-state" aria-live="polite">
                    {draftSaveStatus === "dirty"
                      ? "有未保存修改"
                      : draftSaveStatus === "saving"
                        ? "正在保存到云端…"
                        : draftSaveStatus === "saved"
                          ? "已保存到云端"
                          : draftSaveStatus === "error"
                            ? "云端保存失败，可点击保存版本重试"
                            : "内容变动后需重新确认终稿"}
                  </div>
                  <Hint>
                    实际字数：
                    {state.draft.script.text.replace(/\s/g, "").length}；
                    {state.draft.script.text.length} / 10000
                    字符（数字人口播上限）；标题{" "}
                    {state.draft.script.title.length} / 120 字符。AI 改写最多
                    20000 字符。
                  </Hint>
                </>
              ) : (
                <Empty
                  title={rewriting ? "正在生成二创文案" : "等待生成二创文案"}
                  description="在上方选择方式并点击生成，结果将在这里出现。"
                  action={
                    !state.draft.script.original && !rewriting ? (
                      <Button
                        variant="quiet"
                        disabled={readOnly}
                        onClick={() =>
                          patchDraft({
                            script: {
                              ...state.draft.script,
                              resultKind: "manual",
                              text: "",
                              confirmed: false,
                            },
                          })
                        }
                      >
                        手动写稿
                      </Button>
                    ) : undefined
                  }
                />
              )}
              {candidate?.scopeKey === activeScope.key ? (
                <Panel>
                  <p>{candidate.text}</p>
                  <Button
                    onClick={() => {
                      patchDraft({
                        rewriteCandidate: undefined,
                        pendingRewrite: undefined,
                        script: {
                          ...state.draft.script,
                          text: candidate.text,
                          confirmed: false,
                          resultKind: "rewritten",
                        },
                      });
                      setCandidate(undefined);
                    }}
                  >
                    应用候选稿
                  </Button>
                </Panel>
              ) : null}
            </Panel>
          </div>
          {hasResult ? (
            <footer className="creation-action-bar">
              {/* 缺人物不再是拦阻条件：数字人口播页自带「更换 IP」入口，
                  进入后补选即可。文案链路（爆款视频提取）不携带 ipId，
                  若在这里拦死，按钮会永久置灰且无任何原因提示。 */}
              {!person ? (
                <div className="creation-action-note">
                  <small>未选择人物 IP，进入数字人口播页后可选择</small>
                </div>
              ) : null}
              <Button
                variant="primary"
                disabled={
                  readOnly ||
                  !state.draft.script.text.trim() ||
                  oralLengthExceeded
                }
                onClick={() => confirmFinalDraft()}
              >
                确认终稿
              </Button>
              <Button
                variant="outline"
                disabled={readOnly}
                onClick={() => {
                  if (readOnly) return;
                  saveDraft();
                }}
              >
                保存版本
              </Button>
              <Button
                variant="primary"
                disabled={!state.draft.script.confirmed || oralLengthExceeded}
                onClick={() => {
                  patchDraft({ driverMode: "text" });
                  navigate("oral", { returnTo: "copy" });
                }}
              >
                用于数字人口播
              </Button>
            </footer>
          ) : null}
        </>
      )}
      {viewingScript ? (
        <StudioDialog
          title={viewingScript.title || "查看文案"}
          onClose={() => setViewingScript(null)}
        >
          <div className="creation-copy-viewer">
            <p className="creation-copy-viewer__meta">
              {viewingScript.updatedAt
                ? `${viewingScript.updatedAt.slice(0, 16).replace("T", " ")} · `
                : ""}
              {`${viewingScript.text.length} 字 · `}
              {viewingScript.confirmed ? "已确认" : "草稿"}
            </p>
            <pre className="creation-copy-viewer__text">
              {viewingScript.text}
            </pre>
            <div className="creation-copy-viewer__actions">
              <Button
                variant="primary"
                disabled={readOnly}
                onClick={() => {
                  applySavedScript(viewingScript);
                  setViewingScript(null);
                }}
              >
                载入工坊编辑
              </Button>
              <Button variant="outline" onClick={() => setViewingScript(null)}>
                关闭
              </Button>
            </div>
          </div>
        </StudioDialog>
      ) : null}
      {viewingExtraction ? (
        <StudioDialog
          title="提取记录详情"
          onClose={() => setViewingExtraction(null)}
        >
          <div className="creation-copy-viewer">
            <p className="creation-copy-viewer__meta">
              {`${viewingExtraction.platform} · `}
              {viewingExtraction.lastExtractedAt.slice(0, 16).replace("T", " ")}
              {viewingExtraction.times > 1
                ? ` · 提取 ${viewingExtraction.times} 次`
                : ""}
              {` · ${shortVideoId(viewingExtraction.videoId)}`}
            </p>
            {viewingExtraction.title ? (
              <p className="creation-copy-viewer__headline">
                {viewingExtraction.title}
              </p>
            ) : null}
            <pre className="creation-copy-viewer__text">
              {viewingExtraction.text || "暂无正文。"}
            </pre>
            <div className="creation-copy-viewer__actions">
              <Button
                variant="primary"
                disabled={readOnly || !viewingExtraction.text}
                onClick={() => {
                  reuseExtraction(viewingExtraction);
                  setViewingExtraction(null);
                }}
              >
                复用到工坊
              </Button>
              <Button
                variant="outline"
                onClick={() => setViewingExtraction(null)}
              >
                关闭
              </Button>
            </div>
          </div>
        </StudioDialog>
      ) : null}
    </section>
  );
}

type ReplicaStage = "source" | "analyzing" | "ready";

function sourceFrameTimestamp(
  selection: AnalysisVersion | null,
): number | undefined {
  if (!selection) return undefined;
  const timestamp = selection.payload.timestamp_seconds;
  if (typeof timestamp === "number" && Number.isFinite(timestamp))
    return timestamp;
  const assetId = selection.payload.source_frame_asset_id;
  if (typeof assetId !== "string") return undefined;
  return readSourceFrameCandidates(selection)?.candidates.find(
    (candidate) => candidate.asset_id === assetId,
  )?.timestamp_seconds;
}

// 审核包样例分镜：仅 review 视觉演示，不参与真实拆解流程。
const REVIEW_SAMPLE_SHOTS: ShotCard[] = [
  {
    shot_id: "shot-1",
    start_time: 0,
    end_time: 5,
    shot_type: "中景",
    composition: "",
    camera_motion: "推进",
    subject: "院落",
    action: "镜头缓推庭院",
    scene: "乡墅庭院",
    spoken_text: "",
    transition: "切镜",
  },
  {
    shot_id: "shot-2",
    start_time: 5,
    end_time: 10,
    shot_type: "近景",
    composition: "",
    camera_motion: "固定",
    subject: "讲解人物",
    action: "人物出镜讲解",
    scene: "庭院",
    spoken_text: "这栋房子的采光设计",
    transition: "切镜",
  },
  {
    shot_id: "shot-3",
    start_time: 10,
    end_time: 15,
    shot_type: "特写",
    composition: "",
    camera_motion: "摇移",
    subject: "外立面",
    action: "外立面细节展示",
    scene: "建筑外立面",
    spoken_text: "",
    transition: "切镜",
  },
];

/** 归一到后端契约的 4–30 秒整数区间（`output_duration_seconds` 是
 * `ge=4, le=30`；16–30 秒为长视频档，需后台启用价目后经 capabilities 放开，
 * 复刻流等调用方维持默认上限 15）。这里曾把时长折叠成 4/15 两档，那是 H3
 * 早期只支持两档时的权宜；PR #160 放开到每秒后，折叠会让提示词上下文里的
 * 时长与实际生成时长对不上——按 12 秒生成、却按 15 秒写提示词。
 * 导出供独立创作页共用：非法时长按钳位处理，不允许任何路径静默回落 8 秒
 * （上线前检查 P1-4）。 */
export function normalizeCustomerDuration(seconds: number, max = 15): number {
  const cap = Math.max(15, Math.min(30, max));
  if (!Number.isFinite(seconds)) return cap;
  return Math.min(cap, Math.max(4, Math.round(seconds)));
}

/** 视频生成的可选时长上限：2K 恒为 15（上游契约）；768P 取 capabilities
 * 下发的长档上限（15 或 30），capabilities 未就绪时按保守值 15。 */
export function customerDurationMax(
  capabilities: IndependentCapabilities | undefined,
  resolution: string,
): number {
  if (resolution === "2K") return 15;
  return Math.max(
    15,
    Math.min(30, capabilities?.max_output_duration_seconds ?? 15),
  );
}

const REPLICA_ANALYSIS_STEPS = ["排队", "AI 拆解", "读取分镜"] as const;
const REPLICA_ANALYSIS_PHASES = {
  CONNECTING: { completed: 0, message: "正在连接拆解服务" },
  PENDING: { completed: 0, message: "拆解任务已排队，等待开始" },
  RUNNING: { completed: 1, message: "正在分析视频画面与口播" },
  SUCCEEDED: { completed: 2, message: "拆解已完成，正在读取分镜" },
  COMPLETE: { completed: 3, message: "拆解完成，分镜表已就绪" },
} as const;

function ReplicaAnalysisProgress({
  phase,
  elapsed,
}: {
  phase: keyof typeof REPLICA_ANALYSIS_PHASES;
  elapsed: number;
}) {
  const { completed, message } = REPLICA_ANALYSIS_PHASES[phase];
  return (
    <div className="creation-replica-progress">
      <div
        aria-label="拆解进度"
        aria-valuemax={REPLICA_ANALYSIS_STEPS.length}
        aria-valuemin={0}
        aria-valuenow={completed}
        aria-valuetext={message}
        className="creation-replica-progress__steps"
        role="progressbar"
      >
        {REPLICA_ANALYSIS_STEPS.map((label, index) => (
          <span
            className={
              index < completed
                ? "is-done"
                : index === completed
                  ? "is-current"
                  : undefined
            }
            key={label}
          >
            {index < completed && <Icon name="check" size={14} />}
            {label}
          </span>
        ))}
      </div>
      <div className="creation-replica-progress__meta">
        <span role="status">{message}</span>
        {phase !== "COMPLETE" && (
          <span role="timer">已等待 {formatExtractionElapsed(elapsed)}</span>
        )}
      </div>
    </div>
  );
}

// 草稿中的合成稿可能已经过旧格式首帧兼容处理。没有版本正文时按手写稿保留。
function matchesCompiledPrompt(text: string, snapshot?: FinalReplicaSnapshot) {
  const compiledText = snapshot?.promptVersion?.payload.prompt_text;
  return (
    typeof compiledText === "string" &&
    (compiledText === text ||
      anchorReplicaPromptToFirstFrame(compiledText) === text)
  );
}

export function ReplicaPage() {
  const {
    state,
    data,
    review,
    discardSavedDraft,
    patchDraft,
    updateData,
    navigate,
    notify,
    openLive,
    user,
    videoCapabilities,
  } = useStudio();
  const readOnly = user.role === "auditor";
  const listedProject = data.projects.find(
    (item) => item.id === state.draft.projectId,
  );
  // 手动复刻刚导入的项目、任务详情返回的老项目都可能不在首屏。
  // 按当前账号和项目单独读取，供首帧、文案共享，不改写全局列表。
  const missingProjectId =
    !review && !listedProject ? state.draft.projectId : undefined;
  const [projectLookup, setProjectLookup] = useState<{
    userId: string;
    id: string;
    project?: Project;
    error?: string;
  }>();
  const lookup =
    projectLookup?.userId === user.id && projectLookup.id === missingProjectId
      ? projectLookup
      : undefined;
  useEffect(() => {
    if (!missingProjectId || lookup) return;
    let active = true;
    const key = { userId: user.id, id: missingProjectId };
    void getProject(missingProjectId)
      .then((project) => {
        if (!active) return;
        if (project?.id !== missingProjectId)
          throw new Error("原项目暂不可用。");
        setProjectLookup({ ...key, project });
      })
      .catch((cause) => {
        if (active)
          setProjectLookup({
            ...key,
            error: customerVisibleErrorMessage(
              cause,
              "读取原项目失败，请重试。",
            ),
          });
      });
    return () => {
      active = false;
    };
  }, [missingProjectId, lookup, user.id]);
  const project = listedProject ?? lookup?.project;
  const referenceAssetId =
    project?.reference_asset_id ?? state.draft.sourceAssetId;
  const { analysisTaskId, analysisTaskStatus } = state.draft;
  const inFlightAnalysisId =
    analysisTaskId &&
    (analysisTaskStatus === "PENDING" || analysisTaskStatus === "RUNNING")
      ? analysisTaskId
      : !analysisTaskId && project?.analysis_status === "PENDING"
        ? (project.analysis_task_id ?? undefined)
        : undefined;
  const storyboardReview = Boolean(
    state.storyboardReviewProjectId &&
      state.storyboardReviewProjectId === state.draft.projectId,
  );
  const source = findSource(
    data.assets,
    data.videos,
    state.draft.sourceId ?? referenceAssetId ?? state.selectedVideoId,
  );
  const [measuredSource, setMeasuredSource] = useState<{
    assetId: string;
    seconds: number;
  }>();
  const knownSourceDuration =
    (state.draft.sourceAssetId === referenceAssetId
      ? state.draft.sourceDurationSeconds
      : undefined) ??
    (measuredSource?.assetId === referenceAssetId
      ? measuredSource?.seconds
      : undefined) ??
    (source?.id === referenceAssetId ? source?.durationSeconds : undefined);
  useEffect(() => {
    if (review || !referenceAssetId || knownSourceDuration) return;
    let active = true;
    void resolveMaterials([`asset:${referenceAssetId}`])
      .then(({ items }) => {
        const seconds = items.find(
          (item) => item.asset_id === referenceAssetId,
        )?.duration_seconds;
        if (active && seconds && Number.isFinite(seconds) && seconds > 0)
          setMeasuredSource({ assetId: referenceAssetId, seconds });
      })
      .catch(() => {
        // 历史素材缺少时长时，等播放器读到元数据或从分镜时间轴补齐。
      });
    return () => {
      active = false;
    };
  }, [knownSourceDuration, referenceAssetId, review]);
  // 参考视频的签名地址 15 分钟就过期，首屏又只给最新几个项目签（2026-12-19 生产
  // 截图：一键复刻失败后打开原项目，参考视频 403 黑屏）。项目来源没有地址时主动
  // 签一次，播放报错时再签一次换上；签不出来给重试入口。
  const sourceIsReference = Boolean(
    referenceAssetId && source?.id === referenceAssetId,
  );
  const [sourceUrl, setSourceUrl] = useState<{
    assetId: string;
    url?: string;
    failed?: boolean;
  }>();
  const resignSourceUrl = useCallback(() => {
    if (!sourceIsReference || !source) return;
    const assetId = source.id;
    setSourceUrl({ assetId });
    void getAssetDownloadUrl(assetId, { fresh: true })
      .then((result) => setSourceUrl({ assetId, url: result.url }))
      .catch(() => setSourceUrl({ assetId, failed: true }));
  }, [source, sourceIsReference]);
  useEffect(() => {
    if (review || !sourceIsReference || source?.url) return;
    if (sourceUrl?.assetId === source?.id) return;
    resignSourceUrl();
  }, [
    resignSourceUrl,
    review,
    source?.id,
    source?.url,
    sourceIsReference,
    sourceUrl,
  ]);
  // 新签的地址优先于首屏签的那个；签失败时把旧地址也拿掉——留着它播放器会
  // 再报一次错，重签就停不下来。
  const playableSource =
    source && sourceUrl?.assetId === source.id
      ? sourceUrl.url
        ? { ...source, url: sourceUrl.url }
        : sourceUrl.failed
          ? { ...source, url: undefined }
          : source
      : source;
  const sourceUnplayable = Boolean(
    sourceIsReference &&
      sourceUrl &&
      sourceUrl.assetId === source?.id &&
      sourceUrl.failed,
  );
  const sourceMediaKey =
    playableSource?.url || playableSource?.poster || playableSource?.id || "";
  const [sourceRatio, setSourceRatio] = useState<{
    source: string;
    ratio: number;
  }>();
  const previewRatio =
    sourceRatio?.source === sourceMediaKey ? sourceRatio.ratio : 9 / 16;
  const selectedFirstFrame = findAsset(data.assets, state.draft.firstFrameId);
  const firstFrameMediaKey =
    selectedFirstFrame?.url ||
    selectedFirstFrame?.poster ||
    selectedFirstFrame?.id ||
    "";
  const [firstFrameRatio, setFirstFrameRatio] = useState<{
    source: string;
    ratio: number;
  }>();
  const firstFramePreviewRatio =
    firstFrameRatio?.source === firstFrameMediaKey
      ? firstFrameRatio.ratio
      : 9 / 16;
  const [stage, setStage] = useState<ReplicaStage>(() =>
    state.draft.projectId ? "ready" : "source",
  );
  const [shots, setShots] = useState<ShotCard[]>([]);
  const [shotIssues, setShotIssues] = useState<ShotConsistencyIssue[]>([]);
  const [sourceReview, setSourceReview] = useState<SourceReview | null>(null);
  const [shotTableContext, setShotTableContext] = useState<
    Record<string, unknown>
  >({});
  // 云端草稿可以直接切到另一个项目。新分镜读取完之前不能沿用前一项目的版本。
  const [shotVersions, setShotVersions] = useState<{
    projectId: string;
    analysisVersionId?: string;
    shotCardVersionId?: string;
  }>();
  const { analysisVersionId, shotCardVersionId } =
    shotVersions && shotVersions.projectId === state.draft.projectId
      ? shotVersions
      : {};
  const [analysisVersionCreatedAt, setAnalysisVersionCreatedAt] =
    useState<string>();
  const [shotsDirty, setShotsDirty] = useState(false);
  const [savingShots, setSavingShots] = useState(false);
  const [shotSaveError, setShotSaveError] = useState("");
  const [originalScript, setOriginalScript] = useState("");
  const [analysisBusy, setAnalysisBusy] = useState(false);
  // 已经扣过拆解费用，分镜读取失败时只允许重读这份结果。
  const [unreadAnalysis, setUnreadAnalysis] = useState<{
    projectId: string;
    task: AnalysisTask;
  }>();
  const completedAnalysis =
    unreadAnalysis && unreadAnalysis.projectId === state.draft.projectId
      ? unreadAnalysis.task
      : undefined;
  const [firstFrameBusy, setFirstFrameBusy] = useState(false);
  const [analysisStatus, setAnalysisStatus] =
    useState<AnalysisTask["status"]>();
  const [analysisError, setAnalysisError] = useState("");
  const [analysisElapsed, setAnalysisElapsed] = useState(0);
  // S8（拆解进度跨会话恢复）：接回的任务用服务端 created_at 当等待起点，
  // 跨会话已等过的分钟数不会从 0 重来；拿到任务前保持 undefined，回落本机起点。
  const analysisWaitStartedRef = useRef<number | undefined>(undefined);
  useEffect(() => {
    if (!analysisBusy) return;
    const started = Date.now();
    const timer = window.setInterval(() => {
      const base = analysisWaitStartedRef.current ?? started;
      setAnalysisElapsed(Math.max(0, Math.floor((Date.now() - base) / 1000)));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [analysisBusy]);
  const [promptText, setPromptText] = useState(state.draft.prompt);
  const [finalSnapshot, setFinalSnapshot] =
    useState<FinalReplicaSnapshot | null>(() =>
      state.draft.projectId ? (state.draft.finalSnapshot ?? null) : null,
    );
  // 16–30s 源片走长档（video_768p_long 价目启用后 capabilities 放开到 30；
  // 2K 恒为 15——上游契约，价目启用也不放开）。档位未启用时钳回 15。
  // 终稿编译（finalInput）与生成上下文（PromptEditor duration_seconds）必须
  // 同源引用这一个上限：终稿入口曾漏带 max 参数按默认 15 钳制，768P 长档
  // 启用后 16–30 秒素材会被按 15 秒编译并误触「源视频长于目标时长」压缩门禁。
  const replicaDurationMax = customerDurationMax(
    videoCapabilities,
    state.draft.resolution,
  );
  const replicaDuration = normalizeCustomerDuration(
    state.draft.duration,
    replicaDurationMax,
  );
  const finalInput = {
    projectId: state.draft.projectId ?? "",
    scriptText: state.draft.script.text,
    firstFrameAssetId: state.draft.firstFrameId ?? "",
    // 时长逐秒下发。早期 H3 只支持 4/15 两档，这里曾折叠成
    // `duration <= 9 ? 4 : 15`；PR #160 把契约放开到 4–15 每秒后该映射即失效，
    // 默认 8 秒会被悄悄发成 4 秒。与 generation_context 共用同一个归一函数，
    // 免得两处对「目标时长」的理解再次走岔。
    duration: replicaDuration,
    resolution: (state.draft.resolution === "2K" ? "2K" : "768P") as
      | "768P"
      | "2K",
    ratio: state.draft.ratio as GenerationRatio,
    shotCardVersionId,
  };
  // 正文为空时不算就绪：快照还在、文本被清空（或草稿恢复出脱节数据）时，
  // 「已完成」徽标与「去 AI 视频创作」不能凭空放行一个空交付物。
  const finalReady =
    Boolean(promptText.trim()) &&
    finalSnapshot?.inputKey === replicaInputKey(finalInput);
  // finalSnapshot 只在挂载时读一次草稿：草稿是异步恢复的，挂载时 projectId 还没到，
  // 刷新后草稿里的快照就再也读不进来，「已完成」状态凭空消失。项目 id 变化时补读一次。
  // 不能无差别跟随草稿：改镜头会就地清空快照（不落库），跟随会把清空结果复原。
  const snapshotProjectIdRef = useRef(state.draft.projectId);
  useEffect(() => {
    if (snapshotProjectIdRef.current === state.draft.projectId) {
      return;
    }
    snapshotProjectIdRef.current = state.draft.projectId;
    // 从云端直接恢复另一份草稿不会重挂页面，编辑状态与正文必须一并换源。
    promptTypedThisMountRef.current = false;
    promptTextRef.current = state.draft.prompt;
    promptEditedRef.current = state.draft.promptEdited === true;
    compiledPromptRef.current = matchesCompiledPrompt(
      state.draft.prompt,
      state.draft.finalSnapshot,
    );
    setPromptText(state.draft.prompt);
    setUnreadAnalysis(undefined);
    setDedupeDialogOpen(false);
    setFinalSnapshot(
      state.draft.projectId ? (state.draft.finalSnapshot ?? null) : null,
    );
  }, [
    state.draft.projectId,
    state.draft.finalSnapshot,
    state.draft.prompt,
    state.draft.promptEdited,
  ]);
  const [promptNameOpen, setPromptNameOpen] = useState(false);
  const [promptName, setPromptName] = useState("");
  const [savingPrompt, setSavingPrompt] = useState(false);

  const [restoreBusy, setRestoreBusy] = useState(false);
  // 拆解历史弹窗（用户拍板 2026-11-15）：对话框形态不占常驻空间；载入任一
  // 历史版本走既有恢复链路（restoreSavedProject 指定分析版本）。
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyItems, setHistoryItems] = useState<
    Array<{
      id: string;
      version_number: number;
      asset_id: string;
      created_at: string;
    }>
  >([]);
  const [historyError, setHistoryError] = useState("");
  const [loadingVersionId, setLoadingVersionId] = useState("");
  const [restoreError, setRestoreError] = useState("");
  const [cancellationNotices, setCancellationNotices] = useState<
    Record<string, string>
  >({});
  const requestPreviousCancellation = async (
    taskId: string | undefined,
    status: string | undefined,
  ) => {
    if (!taskId || (status !== "PENDING" && status !== "RUNNING")) return;
    setCancellationNotices((current) => ({
      ...current,
      [taskId]: "正在请求取消旧拆解任务，尚未确认受理；旧任务可能仍在进行。",
    }));
    const message = await cancelPreviousAnalysisTask(taskId);
    setCancellationNotices((current) => ({ ...current, [taskId]: message }));
  };
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const uploadOperationRef = useRef(0);
  const uploadAbortRef = useRef<AbortController | null>(null);
  const restoreOperationRef = useRef(0);
  const restoredProjectIdRef = useRef<string | undefined>(undefined);
  const restoreSuppressedRef = useRef(false);
  const promptSaveOperationRef = useRef(0);
  const shotSaveOperationRef = useRef(0);
  const promptEditVersionRef = useRef(0);
  // 拆解完成回调用：比对发起时的项目，防止换视频后的旧结果覆盖新状态。
  const analysisProjectRef = useRef<string | undefined>(undefined);
  const promptTextRef = useRef(promptText);
  const promptEditedRef = useRef(
    state.draft.projectId === project?.id && state.draft.promptEdited === true,
  );
  const promptTypedThisMountRef = useRef(false);
  const latestDraftRef = useRef(state.draft);
  const patchDraftRef = useRef(patchDraft);
  const replicaOperationRef = useRef(0);
  // S8：挂载期自动接回在途拆解任务（定义 startAnalysis 后立即回填）。
  const startAnalysisRef = useRef<() => Promise<void>>(async () => {});
  // S8：同一 taskId 只自动接回一次——StrictMode 双执行、状态刷新都不重复触发。
  const autoResumeTaskRef = useRef<string | undefined>(undefined);
  // S8：拆解会话号。换源 / 重来会前进一位并立即释放忙碌态：旧会话迟到收尾
  // （取消失败时轮询可能还要跑很久）不得再把界面按在“拆解中”。
  const analysisSessionRef = useRef(0);
  // 历史恢复的在途标记走 ref 镜像：挂载期自动接回要在同一个 effect 批次里
  // 判断恢复是否还在途（state 更新要到下一轮渲染才可见）。
  const restoreBusyRef = useRef(false);
  const replicaContextRef = useRef("");
  replicaContextRef.current = JSON.stringify({
    draftId: state.draft.id,
    projectId: state.draft.projectId,
    sourceId: state.draft.sourceId,
    shotCardVersionId,
    promptText,
    originalScript,
    shots,
    scriptText: state.draft.script.text,
    scriptConfirmed: state.draft.script.confirmed,
    duration: state.draft.duration,
    resolution: state.draft.resolution,
    count: state.draft.count,
    ratio: state.draft.ratio,
  });
  if (
    !promptTypedThisMountRef.current &&
    state.draft.projectId === project?.id &&
    state.draft.promptEdited === true
  ) {
    promptTextRef.current = state.draft.prompt;
    promptEditedRef.current = true;
  } else {
    promptTextRef.current = promptText;
  }
  latestDraftRef.current = state.draft;
  patchDraftRef.current = patchDraft;

  // hasShots 前置计算以避免前向引用问题（用于满足 biome 的完整性检查）
  const displayShots =
    shots.length > 0 && shotVersions?.projectId === state.draft.projectId
      ? shots
      : review && stage === "ready"
        ? REVIEW_SAMPLE_SHOTS
        : [];
  const hasShots = stage === "ready" && displayShots.length > 0;
  // 可自动修正的位移方向矛盾在本地改完后即从待确认清单消失，无需等下一轮保存回包。
  const pendingShotIssues = pendingShotConsistencyIssues(
    displayShots,
    shotIssues,
  );
  // 上一版已就绪时，重新拆解不卸载首帧与文案编辑器。
  const analysisAvailable = Boolean(
    !completedAnalysis &&
      project &&
      (displayShots.length > 0 ||
        (!analysisBusy && project.analysis_status === "READY")),
  );
  const analysisPhase = analysisBusy
    ? analysisStatus === "FAILED"
      ? null
      : (analysisStatus ?? "CONNECTING")
    : hasShots && !analysisError
      ? "COMPLETE"
      : null;

  useEffect(
    () => () => {
      analysisProjectRef.current = undefined;
      analysisSessionRef.current += 1;
      uploadOperationRef.current += 1;
      uploadAbortRef.current?.abort();
      restoreOperationRef.current += 1;
      promptSaveOperationRef.current += 1;
      shotSaveOperationRef.current += 1;
      restoredProjectIdRef.current = undefined;
      restoreSuppressedRef.current = false;
    },
    [],
  );

  // 终稿指纹只存在内存里的话，刷新或重进页面就会退回"待合成"，而上游其实没有任何变化。
  // 与草稿一起持久化，恢复时按 inputKey 比对即可判定是否仍然有效。
  const applyFinalSnapshot = (snapshot: FinalReplicaSnapshot | null) => {
    setFinalSnapshot(snapshot);
    patchDraftRef.current({ finalSnapshot: snapshot ?? undefined });
  };

  // promptText 是否由"合成最终提示词"写入（而非用户手敲）：上游变化时只作废这一种。
  const compiledPromptRef = useRef(false);

  // 上游内容变化后旧稿已作废：留着它会让用户在"待合成"下点击送生成并撞 409。
  // 返回是否真的清掉了由合成写入的正文，交给调用方决定怎么提示。
  const invalidateStaleFinalPrompt = () => {
    applyFinalSnapshot(null);
    if (!compiledPromptRef.current) return false;
    compiledPromptRef.current = false;
    setPromptText("");
    promptTextRef.current = "";
    promptEditedRef.current = false;
    patchDraftRef.current({ prompt: "", promptEdited: false });
    return true;
  };

  const resetReplicaState = () => {
    // 换源或重来后，旧任务的轮询与结果读取不能再更新当前页面。
    analysisSessionRef.current += 1;
    setAnalysisBusy(false);
    setUnreadAnalysis(undefined);
    setAnalysisError("");
    setAnalysisStatus(undefined);
    setShots([]);
    setShotIssues([]);
    setSourceReview(null);
    setShotTableContext({});
    shotSaveOperationRef.current += 1;
    setSavingShots(false);
    setShotVersions(undefined);
    setAnalysisVersionCreatedAt(undefined);
    setShotsDirty(false);
    setShotSaveError("");
    setOriginalScript("");
    compiledPromptRef.current = false;
    applyFinalSnapshot(null);
    analysisProjectRef.current = undefined;
  };

  // 重来出路（LEFTOVER-ON-OPEN）：绑上项目后，空态的渲染条件
  // `stage === "source" && !project` 就再也满足不了了——project 是从草稿的
  // projectId 推出来的，页面此前没有任何入口能解开这个绑定，用户想重新开始
  // 只能「更换来源视频」（得先有个新文件）。这里把绑定连同云端存的上次内容
  // 一起清掉，页面才真的回到起点。
  const startFreshReplica = () => {
    if (readOnly) return;
    // 保留旧任务标识用于明确反馈；本地清空不代表云端已停止。
    uploadOperationRef.current += 1;
    uploadAbortRef.current?.abort();
    const previousTaskId = state.draft.analysisTaskId;
    const previousTaskStatus = state.draft.analysisTaskStatus;
    restoreOperationRef.current += 1;
    restoredProjectIdRef.current = undefined;
    restoreSuppressedRef.current = false;
    restoreBusyRef.current = false;
    setRestoreBusy(false);
    setRestoreError("");
    resetReplicaState();
    setPromptText("");
    promptTextRef.current = "";
    promptEditedRef.current = false;
    promptTypedThisMountRef.current = false;
    setStage("source");
    patchDraft({
      projectId: undefined,
      sourceId: undefined,
      sourceAssetId: undefined,
      sourceDurationSeconds: undefined,
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      analysisTaskId: undefined,
      analysisTaskStatus: undefined,
      prompt: "",
      promptEdited: false,
      script: createDraft().script,
      scriptEdited: false,
    });
    discardSavedDraft();
    void requestPreviousCancellation(previousTaskId, previousTaskStatus);
    notify(
      "已清空本页复刻内容，云端取消结果请查看页面提示；原项目和任务记录仍保留。",
    );
  };

  const restoreSavedProject = useCallback(
    async (target: Project, force = false, analysisId?: string) => {
      if (restoreSuppressedRef.current) return;
      if (!force && restoredProjectIdRef.current === target.id) return;
      const operation = ++restoreOperationRef.current;
      const sessionCurrent = capturePromptSession();
      const promptVersionAtStart = promptEditVersionRef.current;
      restoredProjectIdRef.current = target.id;
      restoreBusyRef.current = true;
      setRestoreBusy(true);
      setRestoreError("");
      try {
        // S14：四个历史接口分开结算——任一项失败只降级该项，不再连累已经拿到的
        // 分镜 / 文案 / 提示词（此前 Promise.all 任一失败，整页只剩错误提示）。
        const [shotResult, analysisResult, promptResult, scriptResult] =
          await Promise.allSettled([
            getLatestProjectShotCards(target.id),
            analysisId
              ? getAnalysisVersionOrNull(analysisId)
              : getProjectAnalysisOrNull(target.id),
            getLatestGenerationPrompt(target.id),
            getLatestScriptVersion(target.id),
          ]);
        if (operation !== restoreOperationRef.current) return;
        // 切换到另一个尚在补查的项目时，下一次恢复还没有开始，操作号仍相同。
        if (
          !sessionCurrent() ||
          latestDraftRef.current.projectId !== target.id
        ) {
          restoredProjectIdRef.current = undefined;
          return;
        }

        // 分镜是历史恢复的主体：它失败仍走「整体失败 + 重试」路径。
        if (shotResult.status === "rejected") {
          restoredProjectIdRef.current = undefined;
          setRestoreError(
            customerVisibleErrorMessage(
              shotResult.reason,
              "历史分镜读取失败，请重试。",
            ),
          );
          return;
        }

        const latestShotVersion = shotResult.value;
        const analysisVersion =
          analysisResult.status === "fulfilled" ? analysisResult.value : null;
        const outdatedShotCard = Boolean(
          analysisVersion &&
            latestShotVersion &&
            latestShotVersion.payload.source_analysis_version_id !==
              analysisVersion.id,
        );
        // 分镜、台词和问题必须属于同一分析；新拆解期间可能短暂读到上一版镜头卡。
        const shotVersion = outdatedShotCard ? null : latestShotVersion;
        const promptState =
          promptResult.status === "fulfilled"
            ? promptResult.value
            : EMPTY_GENERATION_VERSION_STATE;
        const scriptState =
          scriptResult.status === "fulfilled"
            ? scriptResult.value
            : EMPTY_GENERATION_VERSION_STATE;
        const partialFailures: string[] = [];
        if (analysisResult.status === "rejected")
          partialFailures.push("视频拆解");
        if (promptResult.status === "rejected")
          partialFailures.push("视频生成提示词");
        if (scriptResult.status === "rejected")
          partialFailures.push("口播文案");

        const shotPayload = shotVersion
          ? (shotVersion.payload as ShotCardPayload)
          : null;
        const analysis = analysisVersion
          ? readAnalysisPayload(analysisVersion)
          : null;
        const restoredShots =
          shotPayload?.shots ??
          (outdatedShotCard ? (analysis?.shots ?? []) : []);
        const original =
          typeof shotPayload?.original_script === "string"
            ? shotPayload.original_script
            : (analysis?.original_script ?? "");
        const savedPromptText = promptState.version?.payload.prompt_text;
        const savedPromptShotId =
          promptState.version?.payload.shot_card_version_id;
        const savedPrompt =
          !promptState.stale &&
          !outdatedShotCard &&
          (!savedPromptShotId || savedPromptShotId === shotVersion?.id) &&
          typeof savedPromptText === "string"
            ? savedPromptText
            : "";
        const savedScriptText = scriptState.version?.payload.full_text;
        const savedScript =
          !scriptState.stale && typeof savedScriptText === "string"
            ? scriptState.version
            : null;
        const currentDraft = latestDraftRef.current;
        const snapshot = currentDraft.finalSnapshot;
        const staleSnapshot = Boolean(
          snapshot &&
            (outdatedShotCard ||
              (shotVersion && snapshot.shotCardVersionId !== shotVersion.id)),
        );
        // 合成稿和手写稿都可能带 promptEdited，只有未改动的合成稿随分镜失效。
        const matchesSnapshot = matchesCompiledPrompt(
          promptTextRef.current,
          snapshot,
        );
        const discardCompiled = staleSnapshot && matchesSnapshot;
        const keepLocalScript = currentDraft.scriptEdited === true;
        const keepLocalPrompt =
          !discardCompiled &&
          (currentDraft.promptEdited === true ||
            promptEditedRef.current ||
            promptEditVersionRef.current !== promptVersionAtStart);
        const promptStillEdited =
          !discardCompiled &&
          (currentDraft.promptEdited === true || promptEditedRef.current);
        const blankScript = createDraft().script;
        const script = keepLocalScript
          ? {
              ...currentDraft.script,
              ...(typeof shotPayload?.original_script === "string"
                ? { original }
                : {}),
            }
          : {
              ...blankScript,
              id: savedScript?.id ?? blankScript.id,
              title: target.name,
              original,
              text: savedScript
                ? (savedScript.payload.full_text as string)
                : original,
              version: savedScript?.version_number ?? 1,
              confirmed: false,
            };
        const restoredPrompt = keepLocalPrompt
          ? promptTextRef.current
          : savedPrompt;
        if (staleSnapshot) setFinalSnapshot(null);
        if (discardCompiled) promptEditedRef.current = false;
        compiledPromptRef.current = keepLocalPrompt
          ? matchesSnapshot
          : Boolean(savedPrompt);

        setShots(restoredShots);
        setSourceReview(
          readSourceReview(
            shotPayload ? shotPayload.source_review : analysis?.source_review,
          ),
        );
        setShotIssues(
          readShotConsistencyIssues(
            shotPayload
              ? shotPayload.consistency_issues
              : analysis?.consistency_issues,
          ),
        );
        setShotTableContext(
          shotVersion?.payload ?? analysisVersion?.payload ?? {},
        );
        setShotVersions({
          projectId: target.id,
          shotCardVersionId: shotVersion?.id || undefined,
          analysisVersionId:
            shotPayload?.source_analysis_version_id ?? analysisVersion?.id,
        });
        setAnalysisVersionCreatedAt(analysisVersion?.created_at);
        setShotsDirty(false);
        setShotSaveError("");
        setOriginalScript(original);
        setPromptText(restoredPrompt);
        promptTextRef.current = restoredPrompt;
        patchDraftRef.current({
          projectId: target.id,
          sourceId: target.reference_asset_id ?? undefined,
          sourceAssetId: target.reference_asset_id ?? undefined,
          prompt: restoredPrompt,
          promptEdited: promptStillEdited,
          ...(staleSnapshot ? { finalSnapshot: undefined } : {}),
          script,
          scriptEdited: keepLocalScript,
        });
        setStage("ready");
        // S14：局部失败时告知缺了哪一块，并保留「重试读取历史分镜」入口补齐。
        if (partialFailures.length > 0) {
          setRestoreError(
            `部分历史内容读取失败（${partialFailures.join("、")}），已恢复其余内容，可重试补齐。`,
          );
        }
      } catch (cause: unknown) {
        if (operation !== restoreOperationRef.current) return;
        restoredProjectIdRef.current = undefined;
        setRestoreError(
          customerVisibleErrorMessage(cause, "历史分镜读取失败，请重试。"),
        );
      } finally {
        if (operation === restoreOperationRef.current) {
          restoreBusyRef.current = false;
          setRestoreBusy(false);
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (
      promptTypedThisMountRef.current ||
      state.draft.projectId !== project?.id ||
      state.draft.promptEdited !== true
    )
      return;
    promptTextRef.current = state.draft.prompt;
    promptEditedRef.current = true;
    setPromptText(state.draft.prompt);
  }, [
    project?.id,
    state.draft.projectId,
    state.draft.prompt,
    state.draft.promptEdited,
  ]);

  const openAnalysisHistory = async () => {
    if (!project) return;
    setHistoryOpen(true);
    setHistoryLoading(true);
    setHistoryError("");
    try {
      const response = await fetchAnalysisVersions(project.id);
      setHistoryItems(response.items);
    } catch (cause) {
      setHistoryError(
        cause instanceof Error ? cause.message : "读取拆解历史失败",
      );
    } finally {
      setHistoryLoading(false);
    }
  };

  const loadAnalysisVersion = async (analysisId: string) => {
    if (!project) return;
    setLoadingVersionId(analysisId);
    try {
      await restoreSavedProject(project, true, analysisId);
      setHistoryOpen(false);
      notify("已载入所选拆解版本。");
    } catch (cause) {
      notify(cause instanceof Error ? cause.message : "载入拆解版本失败");
    } finally {
      setLoadingVersionId("");
    }
  };

  useEffect(() => {
    if (review || !project) return;
    void restoreSavedProject(project);
  }, [project, restoreSavedProject, review]);

  useEffect(
    () => () => {
      replicaOperationRef.current += 1;
    },
    [],
  );

  const replicaProjectId = state.draft.projectId;
  // S13：真实画幅一到手就把草稿画幅对齐过去。首帧已选时以首帧图片为准
  // （i2v 由首帧决定画面比例，用户在首帧面板显式选过 9:16 也要跟随），
  // 否则跟随参考视频；值没变就不写草稿，避免无谓的 inputKey 抖动。
  const alignDraftRatio = (aspect: number) => {
    if (readOnly || review) return;
    const aligned = nearestSourceRatio(aspect);
    if (latestDraftRef.current.ratio !== aligned)
      patchDraft({ ratio: aligned });
  };

  const handleUpload = async (file: File) => {
    if (review || readOnly) {
      notify("审核示例不上传视频。");
      return;
    }
    // S10：选文件后先本地预检，避免整段文件传完、服务端 ffprobe 后才被拒绝。
    // 元数据探测失败只放行——服务端仍会兜底校验，不能因本地读不了就挡住上传。
    // 预检是异步的：先记下当前上传会话，期间用户若已改选来源（「选择已有项目」
    // / 换源等会推进会话号），本次选择在预检完成后整体作废，不抢占新会话。
    const sessionAtPick = uploadOperationRef.current;
    if (file.size > MAX_REPLICA_SOURCE_BYTES) {
      notify("参考视频不能超过 200 MB，请压缩后再上传。");
      return;
    }
    let duration: number | undefined;
    try {
      duration = await readVideoDuration(file);
    } catch {
      duration = undefined;
    }
    if (typeof duration === "number") {
      if (
        duration >
        MAX_REPLICA_SOURCE_SECONDS + REPLICA_DURATION_TOLERANCE_SECONDS
      ) {
        notify("参考视频时长不能超过 30 秒，请裁剪后再上传。");
        return;
      }
      if (
        duration <
        MIN_REPLICA_SOURCE_SECONDS - REPLICA_DURATION_TOLERANCE_SECONDS
      ) {
        notify("参考视频时长不能少于 4 秒，请更换素材。");
        return;
      }
    }
    if (uploadOperationRef.current !== sessionAtPick) return;
    // S11：先记下旧任务的 id / 状态，等上传成功、确认真的换源后再取消；
    // 上传失败时旧任务原样保留，用户仍能看到它的进度或结果。
    const previousTaskId = state.draft.analysisTaskId;
    const previousTaskStatus = state.draft.analysisTaskStatus;
    const operation = ++uploadOperationRef.current;
    promptSaveOperationRef.current += 1;
    setSavingPrompt(false);
    uploadAbortRef.current?.abort();
    restoreSuppressedRef.current = true;
    setRestoreError("");
    const abortController = new AbortController();
    uploadAbortRef.current = abortController;
    notify("正在上传参考视频…");
    try {
      // 进度事件每秒可达数十次：按整十档节流，避免逐条 notify 把整棵树
      // 拖进重渲染。档位只前进不后退，进度回调乱序时也保持单调。
      let notifiedStep = -1;
      const uploaded = await uploadWorkbenchSourceVideo(
        file,
        (percent) => {
          if (operation !== uploadOperationRef.current) return;
          const step = Math.min(
            100,
            Math.max(0, Math.floor(percent / 10) * 10),
          );
          if (step <= notifiedStep) return;
          notifiedStep = step;
          notify(`参考视频上传中 ${step}%`);
        },
        abortController.signal,
      );
      if (operation !== uploadOperationRef.current) return;
      // 取消结果单独展示，不能把换源成功当作已停止或已退积分。
      await requestPreviousCancellation(previousTaskId, previousTaskStatus);
      if (operation !== uploadOperationRef.current) return;
      restoreOperationRef.current += 1;
      restoreBusyRef.current = false;
      setRestoreBusy(false);
      resetReplicaState();
      setPromptText("");
      promptTextRef.current = "";
      promptEditedRef.current = false;
      promptTypedThisMountRef.current = false;
      const blankScript = {
        ...createDraft().script,
        title: uploaded.project?.name ?? file.name,
      };
      patchDraft({
        firstFrameId: undefined,
        firstFrameSelectionVersionId: undefined,
        projectId: uploaded.projectId,
        sourceId: uploaded.assetId,
        sourceAssetId: uploaded.assetId,
        sourceDurationSeconds: uploaded.durationSeconds ?? duration,
        analysisTaskId: uploaded.analysisTaskId,
        analysisTaskStatus: uploaded.analysisTaskStatus,
        prompt: "",
        promptEdited: false,
        script: blankScript,
        scriptEdited: false,
      });
      if (uploaded.project || uploaded.asset) {
        updateData((current) => ({
          ...current,
          projects: uploaded.project
            ? [
                uploaded.project,
                ...current.projects.filter(
                  (project) => project.id !== uploaded.project?.id,
                ),
              ]
            : current.projects,
          assets: uploaded.asset
            ? [
                uploaded.asset,
                ...current.assets.filter(
                  (asset) => asset.id !== uploaded.asset?.id,
                ),
              ]
            : current.assets,
        }));
      }
      restoredProjectIdRef.current = uploaded.projectId;
      restoreSuppressedRef.current = false;
      setStage("ready");
      notify("参考视频已上传，继续拆解会恢复已有任务，不重复创建分析。");
      // 上传即进入复刻流程：来源视频已在手，留在原页只是多一次手工跳转。
      if (state.page !== "replica") navigate("replica");
    } catch (cause: unknown) {
      if (operation !== uploadOperationRef.current) return;
      restoreSuppressedRef.current = false;
      notify(
        customerVisibleErrorMessage(cause, "参考视频上传失败，请稍后重试。"),
      );
    }
  };

  const selectExistingProject = (selectedId: string) => {
    if (readOnly) return;
    const selected = data.projects.find((item) => item.id === selectedId);
    if (!selected) {
      return;
    }
    uploadOperationRef.current += 1;
    promptSaveOperationRef.current += 1;
    setSavingPrompt(false);
    uploadAbortRef.current?.abort();
    restoreSuppressedRef.current = false;
    restoreOperationRef.current += 1;
    restoredProjectIdRef.current = undefined;
    restoreBusyRef.current = false;
    setRestoreBusy(false);
    resetReplicaState();
    setPromptText("");
    promptTextRef.current = "";
    promptEditedRef.current = false;
    promptTypedThisMountRef.current = false;
    setRestoreError("");
    const blankScript = { ...createDraft().script, title: selected.name };
    patchDraft({
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      analysisTaskId: undefined,
      analysisTaskStatus: undefined,
      projectId: selected.id,
      sourceId: selected.reference_asset_id ?? undefined,
      sourceAssetId: selected.reference_asset_id ?? undefined,
      sourceDurationSeconds: undefined,
      prompt: "",
      promptEdited: false,
      script: blankScript,
      scriptEdited: false,
    });
    setStage("ready");
    void restoreSavedProject(selected, true).then(() => {
      if (restoredProjectIdRef.current === selected.id)
        notify(`已载入项目「${selected.name}」的历史分镜，可继续编辑。`);
    });
  };

  // 去重弹窗（用户拍板 2026-11-21 方案 A）：同一参考视频已有拆解结果时，
  // 再次发起先问「复用现有结果」还是「重新拆解」，避免重复计费的无感重拆。
  const [dedupeDialogOpen, setDedupeDialogOpen] = useState(false);
  // 历史还没读到时，草稿里的终态任务可能会把一次点击变成强制付费重拆。
  const awaitingAnalysisHistory =
    !inFlightAnalysisId &&
    !completedAnalysis &&
    Boolean(
      (missingProjectId && !project) ||
        ((missingProjectId || analysisTaskId || analysisTaskStatus) &&
          (restoreBusy || (restoreError && !hasShots))),
    );
  const startAnalysis = async (options?: { skipDedupe?: boolean }) => {
    if (awaitingAnalysisHistory) return;
    if (review || readOnly) {
      notify("审核示例不调用真实接口。");
      return;
    }
    const projectId = state.draft.projectId;
    const assetId =
      state.draft.sourceAssetId ?? project?.reference_asset_id ?? null;
    if (!projectId || !assetId) {
      notify("请先上传或选择来源视频。");
      return;
    }
    // 已有拆解结果且不在途：先弹窗让用户在「复用现有结果 / 重新拆解」间
    // 明确取舍；在途任务与无结果场景直接走原有流程（接回/新建）。
    if (
      !options?.skipDedupe &&
      !inFlightAnalysisId &&
      displayShots.length > 0
    ) {
      setDedupeDialogOpen(true);
      return;
    }
    await runAnalysis();
  };

  /** 去重确认后的实际执行体：S9 未保存修改确认 → 发起/接回拆解。
   * 独立成函数让「复用现有结果」完全绕开计费路径。 */
  const runAnalysis = async () => {
    if (firstFrameBusy && !inFlightAnalysisId) {
      notify("首帧正在生成，请完成后再重新拆解。");
      return;
    }
    const projectId = state.draft.projectId;
    const assetId =
      state.draft.sourceAssetId ?? project?.reference_asset_id ?? null;
    if (!projectId || !assetId) {
      notify("请先上传或选择来源视频。");
      return;
    }
    // S9：重新拆解完成会整体覆盖分镜表并清掉未保存标记，等待期里手改的镜头
    // （动作、口播等）会被静默替换。有未保存修改时先让用户明确取舍。
    if (
      shotsDirty &&
      !window.confirm(
        "分镜有未保存的修改，重新拆解完成后会覆盖这些修改。确定继续？如需保留，请先点“保存为自定义”。",
      )
    ) {
      return;
    }
    restoreOperationRef.current += 1;
    restoredProjectIdRef.current = projectId;
    restoreSuppressedRef.current = false;
    restoreBusyRef.current = false;
    setRestoreBusy(false);
    setRestoreError("");
    analysisProjectRef.current = projectId;
    const sessionCurrent = capturePromptSession();
    const session = ++analysisSessionRef.current;
    const isCurrentAnalysis = () =>
      session === analysisSessionRef.current &&
      analysisProjectRef.current === projectId &&
      latestDraftRef.current.projectId === projectId &&
      sessionCurrent();
    // S8：会话号 + 等待起点。手动启动与挂载期自动接回共用这一条路径。
    analysisWaitStartedRef.current = undefined;
    setAnalysisElapsed(0);
    setAnalysisBusy(true);
    setAnalysisError("");
    setAnalysisStatus(undefined);
    setStage("analyzing");
    notify(
      completedAnalysis
        ? "正在重新读取已完成的拆解结果，不扣积分。"
        : "AI 拆解进行中，离开页面后仍可恢复原任务。",
    );
    try {
      // 在途任务一律复用（跨会话自动接回也走这条分支）：已有分镜只说明上一版
      // 结果还在，不代表可以重复提交——新建会为同一份拆解计费两次。SUCCEEDED
      // 却没拿到分镜（视频过短、无有效镜头）时必须强制重跑，否则「重新拆解」
      // 永远复用已完成的任务，陷入拿不到分镜的死循环；FAILED 与「已有分镜的
      // 显式重跑」同样强制新建。
      const task =
        completedAnalysis ??
        (inFlightAnalysisId
          ? await getAnalysisTask(inFlightAnalysisId)
          : await startVideoAnalysis(
              projectId,
              assetId,
              undefined,
              Boolean(
                displayShots.length || analysisTaskId || analysisTaskStatus,
              ),
            ));
      if (!isCurrentAnalysis()) return;
      patchDraft({ analysisTaskId: task.id, analysisTaskStatus: task.status });
      setAnalysisStatus(task.status);
      // S8：接回的任务以服务端 created_at 为等待起点（本机时钟偏差由计时端钳零）。
      const createdAtMs = task.created_at
        ? Date.parse(task.created_at)
        : Number.NaN;
      analysisWaitStartedRef.current = Number.isFinite(createdAtMs)
        ? createdAtMs
        : undefined;
      if (analysisWaitStartedRef.current !== undefined)
        setAnalysisElapsed(
          Math.max(0, Math.floor((Date.now() - createdAtMs) / 1000)),
        );
      const completed =
        completedAnalysis ??
        (await waitForAnalysisTask(task.id, (updated) => {
          if (isCurrentAnalysis()) setAnalysisStatus(updated.status);
        }));
      if (!isCurrentAnalysis()) {
        return; // 等待期间用户更换了来源视频，丢弃旧项目的拆解结果。
      }
      setAnalysisStatus("SUCCEEDED");
      patchDraft({ analysisTaskStatus: "SUCCEEDED" });
      const analysisVersion = await getLatestProjectAnalysis(projectId).catch(
        () => undefined,
      );
      const analysisShots: ShotCard[] = analysisVersion
        ? (readAnalysisPayload(analysisVersion)?.shots ?? [])
        : [];
      // 分镜由分析 Worker 原子落库，页面只恢复已完成结果。
      const latestShotVersion = await getLatestProjectShotCards(
        projectId,
      ).catch(() => null);
      const shotsFresh =
        latestShotVersion &&
        latestShotVersion.payload.source_analysis_version_id ===
          analysisVersion?.id;
      if (!isCurrentAnalysis()) return;
      const shotVersion = shotsFresh ? latestShotVersion : null;
      if (
        !shotVersion ||
        !analysisVersion ||
        (completed?.result_version_id &&
          completed.result_version_id !== analysisVersion.id)
      ) {
        setUnreadAnalysis({ projectId, task: completed ?? task });
        setShotVersions(undefined);
        setShots([]);
        setShotsDirty(false);
        invalidateStaleFinalPrompt();
        patchDraft({
          firstFrameId: undefined,
          firstFrameSelectionVersionId: undefined,
          frameConfirmed: false,
        });
        setStage("ready");
        setAnalysisError(
          "拆解已完成，分镜尚未就绪。请重新读取拆解结果，重读不扣积分。",
        );
        return;
      }
      setUnreadAnalysis(undefined);
      const shotPayload = shotVersion.payload as ShotCardPayload;
      const script =
        typeof shotPayload?.original_script === "string"
          ? shotPayload.original_script
          : analysisVersion
            ? (readAnalysisPayload(analysisVersion)?.original_script ?? "")
            : "";
      const finalShots = shotPayload.shots ?? analysisShots;
      setShots(finalShots);
      setAnalysisVersionCreatedAt(analysisVersion?.created_at);
      setSourceReview(readSourceReview(shotPayload.source_review));
      setShotIssues(readShotConsistencyIssues(shotPayload?.consistency_issues));
      setShotTableContext(
        shotVersion?.payload ?? analysisVersion?.payload ?? {},
      );
      setShotVersions({
        projectId,
        shotCardVersionId: shotVersion.id,
        analysisVersionId: analysisVersion?.id,
      });
      setShotsDirty(false);
      setShotSaveError("");
      setOriginalScript(script);
      // Analysis contains source facts only. Preserve any user-edited final draft.
      // 以内容判断"是否用户改过"：scriptEdited 一旦置位就不会自动复位，
      // 用它做守卫会让后续拆解结果永远回填不进草稿。
      const draftScript = latestDraftRef.current.script;
      const scriptUntouched = draftScript.text === draftScript.original;
      if (
        !draftScript.confirmed &&
        scriptUntouched &&
        draftScript.original !== script
      ) {
        patchDraft({
          script: {
            ...draftScript,
            original: script,
            text: script,
            confirmed: false,
          },
          // 回填的是拆解原文，不是用户改动；显式复位否则下一次守卫会误判为"已编辑"。
          scriptEdited: false,
        });
      }
      // 接回已完成的同一任务不应作废已经核对过的首帧和终稿。
      if (
        analysisVersionId !== analysisVersion?.id ||
        shotCardVersionId !== shotVersion.id
      )
        invalidateStaleFinalPrompt();
      setStage("ready");
      notify("拆解完成。请确认文案和置换首帧，再合成最终提示词。");
    } catch (cause: unknown) {
      if (!isCurrentAnalysis()) return;
      const taskId = latestDraftRef.current.analysisTaskId;
      if (taskId) {
        const task = await getAnalysisTask(taskId).catch(() => null);
        if (!isCurrentAnalysis()) return;
        if (task?.status === "FAILED")
          patchDraft({ analysisTaskStatus: "FAILED" });
      }
      setStage("ready");
      const message = customerVisibleErrorMessage(
        cause,
        "AI 拆解失败，请稍后重试。",
      );
      // P1-4：失败卡片带「任务编号 + 问题编号」，用户截图报障即可直查。
      const reference = analysisFailureReference(cause);
      const failureText = reference ? `${message}（${reference}）` : message;
      setAnalysisError(failureText);
      notify(failureText);
      // 服务端已给出需要多少积分；把钱包侧栏一并打开，省掉用户自己找入口。
      if (isInsufficientCredits(cause)) openLive("wallet");
    } finally {
      // 守卫提前返回时也要解除忙碌态，否则按钮会永久停在“拆解中”。
      // 已被换源 / 重来接管（会话号前进）时不清：忙碌指示已属于新会话。
      if (analysisSessionRef.current === session) setAnalysisBusy(false);
    }
  };
  startAnalysisRef.current = startAnalysis;

  // S8（拆解进度跨会话恢复）：应用重启 / 重新进入后，草稿里排队中 / 运行中的
  // 任务此前没有任何消费者——界面退回「启动 AI 拆解」，而任务其实在服务端照跑。
  // 挂载后自动接回：走 startAnalysis 的在途分支（getAnalysisTask + 等待终态），
  // 不新建任务、也不重复计费。要等历史恢复结束再跑——本 effect 声明在恢复
  // effect 之后，同一批次里先由它发起恢复并把 restoreBusyRef 置位，因此守卫
  // 必须读 ref 镜像让路（state 要到下一轮渲染才可见；只读 state 会放行接回，
  // startAnalysis 前进 restoreOperationRef 把在途恢复静默作废）；restoreBusy
  // 同时保留：恢复结束置回 false 时触发本 effect 重跑，接回才真正开始。
  useEffect(() => {
    if (
      review ||
      readOnly ||
      analysisBusy ||
      restoreBusy ||
      restoreBusyRef.current
    )
      return;
    if (restoreSuppressedRef.current) return;
    const taskId = inFlightAnalysisId;
    if (!taskId) return;
    if (autoResumeTaskRef.current === taskId) return;
    if (!project || !(state.draft.sourceAssetId ?? project.reference_asset_id))
      return;
    autoResumeTaskRef.current = taskId;
    void startAnalysisRef.current();
  }, [
    analysisBusy,
    inFlightAnalysisId,
    project,
    readOnly,
    restoreBusy,
    review,
    state.draft.sourceAssetId,
  ]);

  // customName 为空串时按日期自动命名：供「存入我的提示词」一键直存。
  const saveAsCustomPrompt = async (customName: string) => {
    if (review || readOnly) {
      notify("审核示例不调用真实接口。");
      return;
    }
    const projectId = state.draft.projectId;
    if (!projectId) {
      notify("请先上传或选择来源视频。");
      return;
    }
    setSavingPrompt(true);
    const operation = ++promptSaveOperationRef.current;
    const editVersion = promptEditVersionRef.current;
    const submittedPrompt = promptTextRef.current;
    try {
      await saveGenerationPrompt(projectId, {
        name:
          customName.trim() ||
          `复刻提示词 ${new Date().toLocaleDateString("zh-CN")}`,
        prompt_text: submittedPrompt,
        generation_context: {
          route: "replica",
          project_id: projectId,
          source_asset_id: latestDraftRef.current.sourceAssetId,
          first_frame_asset_id: latestDraftRef.current.firstFrameId,
          duration_seconds: replicaDuration,
          ratio: latestDraftRef.current.ratio as GenerationRatio,
        },
      });
      const stillCurrent =
        operation === promptSaveOperationRef.current &&
        editVersion === promptEditVersionRef.current &&
        latestDraftRef.current.projectId === projectId &&
        promptTextRef.current === submittedPrompt;
      if (!stillCurrent) {
        if (latestDraftRef.current.projectId === projectId)
          notify("提交时的 Prompt 已保存，当前修改仍需再次保存。");
        return;
      }
      // Saving a reusable template does not revert the authoritative local draft.
      patchDraftRef.current({ prompt: submittedPrompt, promptEdited: true });
      notify("已保存到我的提示词，视频生成页可直接导入。");
      setPromptNameOpen(false);
    } catch (cause: unknown) {
      if (operation === promptSaveOperationRef.current)
        notify(
          customerVisibleErrorMessage(
            cause,
            "保存自定义提示词失败，请稍后重试。",
          ),
        );
    } finally {
      if (operation === promptSaveOperationRef.current) setSavingPrompt(false);
    }
  };

  // 复刻链路到此交付提示词；生成与付费在 AI 视频创作页完成。
  // 与按钮 disabled 同源：上游变化会清空 finalReady，这里兜底挡住把过期稿
  // 带进生成页的其他调用路径。
  const goToVideoCreation = () => {
    const text = promptTextRef.current;
    if (!finalReady || !text) {
      notify("请先合成最终提示词，并确保与当前设置一致。");
      return;
    }
    // 立即持久化：跳转后用户可能立刻刷新或退出，这份交付稿不能只停在
    // 2 秒防抖窗口里。
    patchDraft({ prompt: text, promptEdited: true }, { persistNow: true });
    navigate("video");
    notify("最终提示词已带入 AI 视频创作页。");
  };

  const updateShot = (index: number, patch: Partial<ShotCard>) => {
    if (readOnly || savingShots) return;
    const current = shots[index];
    if (
      !current ||
      JSON.stringify(current) === JSON.stringify({ ...current, ...patch })
    )
      return;
    setShots((current) =>
      current.map((shot, shotIndex) =>
        shotIndex === index ? { ...shot, ...patch } : shot,
      ),
    );
    setShotsDirty(true);
    setSourceReview({
      status: "INCOMPLETE",
      attempted: false,
      issues: [
        {
          code: "SOURCE_REVIEW_STALE",
          shot_id: patch.shot_id ?? shots[index]?.shot_id,
          message: "分镜已人工修改，原片校对结果需重新确认。",
        },
      ],
    });
    setShotSaveError("");
    setFinalSnapshot(null);
    // TODO: H3 草稿功能的 UI 组件
  };

  const saveShotEdits = async () => {
    if (
      readOnly ||
      savingShots ||
      !analysisVersionId ||
      (!shotsDirty && !storyboardReview && pendingShotIssues.length === 0)
    )
      return;
    if (shots.some((shot) => shot.end_time < shot.start_time)) {
      setShotSaveError("结束时间不能早于开始时间。");
      return;
    }
    setSavingShots(true);
    setShotSaveError("");
    const operation = ++shotSaveOperationRef.current;
    const projectId = latestDraftRef.current.projectId;
    // 场景位移与位移方向矛盾（FACTS_DIRECTION_CONFLICT）可直接归一，避免用户被
    // 卡在“确认不了分镜”。
    const repair = repairShotConsistencyConflicts(shots, shotIssues);
    const shotsToSave = repair.shots;
    if (repair.repaired > 0) {
      setShots(shotsToSave);
      setShotsDirty(true);
    }
    try {
      const saved = await saveShotCards(analysisVersionId, shotsToSave);
      if (
        operation !== shotSaveOperationRef.current ||
        latestDraftRef.current.projectId !== projectId
      )
        return;
      setShotVersions((current) =>
        current &&
        current.projectId === projectId &&
        current.analysisVersionId === analysisVersionId
          ? { ...current, shotCardVersionId: saved.id }
          : current,
      );
      // 保存端会按事实重新派生旧字段；页面和后续复制都使用同一份已保存结果。
      if (Array.isArray(saved.payload?.shots))
        setShots(saved.payload.shots as ShotCard[]);
      setSourceReview(readSourceReview(saved.payload?.source_review));
      setShotIssues(
        readShotConsistencyIssues(saved.payload?.consistency_issues),
      );
      if (saved.payload) setShotTableContext(saved.payload);
      if (typeof saved.payload?.original_script === "string") {
        const original = saved.payload.original_script;
        const currentScript = latestDraftRef.current.script;
        setOriginalScript(original);
        if (currentScript.original !== original) {
          const untouched = currentScript.text === currentScript.original;
          patchDraft({
            script: {
              ...currentScript,
              original,
              ...(untouched ? { text: original, confirmed: false } : {}),
            },
            ...(untouched ? { scriptEdited: false } : {}),
          });
        }
      }
      setShotsDirty(false);
      // 分镜换了新版本，之前合成的终稿已不对应，留着只会误导用户去点送生成。
      const invalidated = invalidateStaleFinalPrompt();
      const repairedNote = repair.repaired > 0 ? "已自动修正分镜冲突；" : "";
      notify(
        `${repairedNote}${
          storyboardReview
            ? "分镜已保存，自动复刻将在检查通过后继续。"
            : invalidated
              ? "分镜已保存；上游内容已变化，请重新合成最终提示词。"
              : "分镜已保存。"
        }`,
      );
    } catch (cause: unknown) {
      if (
        operation !== shotSaveOperationRef.current ||
        latestDraftRef.current.projectId !== projectId
      )
        return;
      setShotSaveError(customerVisibleErrorMessage(cause, "分镜保存失败。"));
      if (cause instanceof Error && "consistencyIssues" in cause) {
        const issues = readShotConsistencyIssues(cause.consistencyIssues);
        if (issues.length) setShotIssues(issues);
      }
    } finally {
      if (operation === shotSaveOperationRef.current) setSavingShots(false);
    }
  };

  const sourceDuration = displayShots.reduce(
    (duration, shot) => Math.max(duration, shot.end_time),
    0,
  );
  const referenceVideoDuration = knownSourceDuration ?? sourceDuration;
  // 输出时长跟随源视频。复刻页没有时长控件（时长下拉框属于独立创作页的
  // ParameterControls），草稿默认的 8 秒对用户既不可见也不可改；源视频在上传时
  // 已被限定为 4–30 秒（16–30 秒走长档 video_768p_long，需后台启用价目，
  // capabilities 未放开时 normalizeCustomerDuration 会钳回 15；2K 恒 15），
  // 所以按源时长生成总是可行的。不对齐的话，15 秒的源在默认 8 秒下必然撞上
  // 压缩门禁，而用户手上没有任何把时长调上去的入口。向上取整是为了让对齐后的
  // 值不会反过来落进 PromptEditor 那 0.25 秒容差的压缩判定里。
  const alignedDuration = sourceDuration
    ? normalizeCustomerDuration(Math.ceil(sourceDuration), replicaDurationMax)
    : 0;
  useEffect(() => {
    if (readOnly || !alignedDuration) return;
    if (state.draft.duration === alignedDuration) return;
    // 走 ref：patchDraft 每次 render 都是新引用，直接依赖会让本 effect 自激。
    patchDraftRef.current({ duration: alignedDuration });
  }, [alignedDuration, readOnly, state.draft.duration]);
  const analysisCheck: ReplicaPreflightCheck = {
    id: "analysis-ready",
    label: "AI 视频拆解",
    blocking: false,
    passed: hasShots && !analysisBusy && !analysisError && !restoreError,
    reason: analysisBusy
      ? "视频仍在拆解，请等待分镜读取完成。"
      : analysisError || restoreError
        ? "拆解结果暂不可用，请按上方错误提示重试。"
        : "尚未生成可用分镜，请先完成 AI 视频拆解。",
  };
  const shotSaveCheck: ReplicaPreflightCheck = {
    id: "shot-edits-saved",
    label: "分镜保存",
    blocking: false,
    passed:
      Boolean(shotCardVersionId) &&
      !shotsDirty &&
      !savingShots &&
      !shotSaveError,
    reason: savingShots
      ? "正在保存分镜，请稍候。"
      : shotSaveError ||
        (shotsDirty
          ? "分镜有未保存修改，请先点击“保存为自定义”。"
          : "尚无有效分镜版本，请先完成视频拆解。"),
  };
  // 分镜一致性没解决前不该再花钱：首帧绑的是当前分镜版本，改完分镜得重出；合成时
  // 服务端本来就会拒绝。清单与首帧面板共用这一句，两处说法一致。
  const shotIssueReason =
    pendingShotIssues.length > 0
      ? `分镜有 ${pendingShotIssues.length} 项待确认（见分镜表上方的“分镜待确认”清单），请逐项修正并保存。`
      : undefined;
  const shotIssueCheck: ReplicaPreflightCheck = {
    id: "shot-issues-resolved",
    label: "分镜确认",
    passed: !shotIssueReason,
    reason: shotIssueReason ?? "分镜没有待确认事项。",
  };
  const manualOpening = shotTableContext.manually_reviewed === true;
  // 分镜第一镜头的时间窗：选帧面板的推荐与最后一步的开场衔接判定都用它，和服务端
  // 合成时的判断同源（开场容差内还要落在第一镜头里）。分镜没读出时为空，两处退回
  // 只看开场容差，仍由服务端在合成时把关。
  const firstShotWindow = openingShotWindow(displayShots[0]);
  const savedOpening =
    manualOpening &&
    analysisVersionId &&
    shotTableContext.source_analysis_version_id === analysisVersionId &&
    shotCardVersionId &&
    shots[0]
      ? { versionId: shotCardVersionId, shot: shots[0] }
      : undefined;
  // 版本缺省会让服务端按原始拆解出图，人工开场尚未确定时只暂停新生成。
  const openingBlockedReason =
    restoreBusy || analysisBusy
      ? "正在读取分镜，请稍后再生成开场首帧。"
      : savingShots || shotsDirty || shotSaveError
        ? shotSaveCheck.reason
        : (restoreError && !hasShots) || (manualOpening && !savedOpening)
          ? "暂时无法确认开场分镜，请先重新读取分镜。"
          : undefined;
  const workflowChecks: ReplicaPreflightCheck[] = [
    {
      id: "workflow-source",
      label: "来源视频",
      passed: Boolean(replicaProjectId && state.draft.sourceAssetId),
      reason: "请先上传参考视频或选择已有项目。",
    },
    analysisCheck,
    shotSaveCheck,
    shotIssueCheck,
    {
      id: "workflow-first-frame",
      label: "首帧选择",
      passed: Boolean(state.draft.firstFrameId),
      reason: "请完成首帧置换并选定一张图片。",
    },
    {
      id: "workflow-script",
      label: "口播文案",
      passed: state.draft.script.confirmed,
      // 与合成控件同口径：口播确认只作建议（#165 已明确“只提醒，不阻止合成
      // 最终提示词”）。页面级清单把它算成硬性缺失会让用户先被告知“还差
      // 这一项”，进到合成区却发现不确认也能合成。
      blocking: false,
      reason: state.draft.script.text.trim()
        ? "请在口播文案区域点击“确认”。"
        : "请确认本视频无口播。",
    },
    {
      id: "workflow-final",
      label: "最终提示词",
      passed: finalReady,
      reason: "前置项目完成后，请合成并核对最终提示词。",
    },
  ];
  const copyShotTable = async () => {
    if (!displayShots.length) {
      notify("暂无可复制的分镜表。");
      return;
    }
    try {
      await navigator.clipboard.writeText(
        formatShotCardsForClipboard(displayShots, {
          ...shotTableContext,
          source_review: sourceReview,
        }),
      );
      notify("分镜表已复制，可直接粘贴到 Excel 或在线表格。");
    } catch {
      notify("复制分镜表失败，请检查剪贴板权限后重试。");
    }
  };
  // 复刻页 ①：三段式长页的步骤导航，滚动中吸顶可见，点击跳转到对应区块。
  const replicaSteps = [
    { id: "replica-step-1", label: "1 视频拆解", done: hasShots },
    {
      id: "replica-step-2",
      label: "2 首帧置换",
      done: Boolean(state.draft.firstFrameId),
    },
    { id: "replica-step-3", label: "3 文案与生成", done: finalReady },
  ];
  const currentStepIndex = replicaSteps.findIndex((step) => !step.done);
  // hash 路由下 href="#…" 会改写页面路由，步骤跳转只用 JS 滚动。
  const scrollToReplicaStep = (id: string) => {
    document.getElementById(id)?.scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  };
  // ② 信息卡的「末次拆解」：当天显示「今天 HH:mm」，跨天带月日。
  const analysisCreatedLabel = (() => {
    if (!analysisVersionCreatedAt) return "—";
    const created = new Date(analysisVersionCreatedAt);
    if (Number.isNaN(created.getTime())) return "—";
    const time = created.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      hour12: false,
      minute: "2-digit",
    });
    return created.toDateString() === new Date().toDateString()
      ? `今天 ${time}`
      : `${created.getMonth() + 1}月${created.getDate()}日 ${time}`;
  })();
  // 「首帧未就绪」在面板内（有文案没首帧）和面板外（两者都没有）两处出现：
  // 分支结构不同、位置也不同，共用一份文案，免得两处措辞各自漂移。
  const missingFirstFrameHint = (
    <Hint>请先完成首帧置换并选定图片，再合成最终提示词。</Hint>
  );
  // 项目列表首屏可能尚未拉到这个项目，已恢复的文案和首帧仍可预览。
  const narrationAvailable =
    replicaProjectId &&
    (analysisAvailable ||
      displayShots.length > 0 ||
      state.draft.firstFrameId ||
      promptText.trim());
  return (
    <section className="creation-page creation-replica">
      <CreationNavigation />
      {Object.entries(cancellationNotices).map(([taskId, message]) => (
        <p key={taskId} role="status" aria-live="polite">
          旧拆解任务 {taskId}：{message}
        </p>
      ))}
      <nav className="replica-steps" aria-label="复刻步骤导航">
        {replicaSteps.map((step, index) => (
          <button
            key={step.id}
            type="button"
            className={
              step.done
                ? "replica-steps__item is-done"
                : index === currentStepIndex
                  ? "replica-steps__item is-current"
                  : "replica-steps__item"
            }
            aria-current={index === currentStepIndex ? "step" : undefined}
            onClick={() => scrollToReplicaStep(step.id)}
          >
            <span className="replica-steps__dot" aria-hidden="true">
              {step.done ? "✓" : index + 1}
            </span>
            {step.label}
          </button>
        ))}
      </nav>
      <div className="creation-replica-flow">
        <section className="creation-workflow-section" id="replica-step-1">
          {/* 拆解历史提升到页面右上角（用户拍板 2026-11-21）：不再埋在
              「拆解控制」面板标题行里，任何滚动位置都能直达。 */}
          <div className="creation-section-header">
            <h2>1 视频拆解</h2>
            {project ? (
              <Button
                variant="quiet"
                disabled={readOnly}
                onClick={() => void openAnalysisHistory()}
              >
                拆解历史
              </Button>
            ) : null}
          </div>
          {missingProjectId && !project ? (
            lookup?.error ? (
              <div className="creation-inline-error" role="alert">
                <span>{lookup.error}</span>
                <Button
                  variant="outline"
                  onClick={() => setProjectLookup(undefined)}
                >
                  重试读取原项目
                </Button>
              </div>
            ) : (
              <Hint>正在读取原项目…</Hint>
            )
          ) : null}
          {stage === "source" && !project && !missingProjectId ? (
            <Panel className="creation-empty-workspace">
              <Empty
                title="先导入参考视频"
                description="上传视频后拆解分镜与文案，选定新首帧后合成最终提示词；也可以选择已有项目继续。"
                action={
                  <div className="creation-upload-row">
                    <Button
                      disabled={readOnly}
                      variant="primary"
                      onClick={() => uploadInputRef.current?.click()}
                    >
                      上传参考视频
                    </Button>
                    {data.projects.length > 0 && (
                      <select
                        aria-label="选择已有项目"
                        className="creation-project-select"
                        defaultValue=""
                        disabled={readOnly}
                        onChange={(event) => {
                          if (event.target.value) {
                            selectExistingProject(event.target.value);
                          }
                        }}
                      >
                        <option value="" disabled>
                          选择已有项目
                        </option>
                        {data.projects.map((item) => (
                          <option key={item.id} value={item.id}>
                            {item.name}
                          </option>
                        ))}
                      </select>
                    )}
                  </div>
                }
              />
            </Panel>
          ) : (
            <>
              <ReplicaMediaRow ratio={previewRatio}>
                <Panel className="creation-replica-video">
                  <div className="creation-panel-title-row">
                    <span>参考视频</span>
                  </div>
                  {/* 不显示来源标注：平台原标题对复刻工作没有信息价值，项目名
                      已在右侧「拆解控制」面板给出定位。 */}
                  <div className="media-frame">
                    <Media
                      asset={playableSource}
                      alt="参考视频"
                      className="creation-replica-video__media"
                      onError={(failedUrl) => {
                        // 新签的地址也播不了就不再重试，交给下面的重试入口。
                        if (!sourceIsReference) return;
                        if (sourceUrl?.url && sourceUrl.url === failedUrl) {
                          setSourceUrl({
                            assetId: sourceUrl.assetId,
                            failed: true,
                          });
                          return;
                        }
                        resignSourceUrl();
                      }}
                      onAspectRatioChange={(ratio) => {
                        setSourceRatio({ source: sourceMediaKey, ratio });
                        // 首帧已选时它的真实比例优先，源视频只在没有首帧时兜底。
                        if (!state.draft.firstFrameId) alignDraftRatio(ratio);
                      }}
                      onVideoDurationChange={(seconds) => {
                        if (
                          referenceAssetId &&
                          source?.id === referenceAssetId &&
                          !knownSourceDuration &&
                          Number.isFinite(seconds) &&
                          seconds > 0
                        )
                          setMeasuredSource({
                            assetId: referenceAssetId,
                            seconds,
                          });
                      }}
                      presentation="video"
                      aspectRatio="adaptive"
                    />
                    {sourceUnplayable && (
                      <Hint>
                        参考视频暂时无法播放，重新读取后再继续。
                        <Button onClick={resignSourceUrl}>
                          重新读取参考视频
                        </Button>
                      </Hint>
                    )}
                  </div>
                </Panel>
                <Panel className="creation-replica-analyze">
                  <div className="creation-panel-title-row">
                    <span>拆解控制</span>
                    <span className="creation-replica-meta">
                      <span className="creation-replica-project-name">
                        {project?.name}
                      </span>
                      {hasShots && (
                        <small>已拆解 {displayShots.length} 个镜头</small>
                      )}
                    </span>
                  </div>
                  <div className="creation-replica-stats">
                    <div className="creation-replica-stat is-gold">
                      <span>视频时长</span>
                      <strong>
                        {referenceVideoDuration > 0
                          ? `${referenceVideoDuration.toFixed(1)} 秒`
                          : referenceAssetId
                            ? "待获取"
                            : "—"}
                      </strong>
                    </div>
                    <div className="creation-replica-stat is-gold">
                      <span>拆解镜头</span>
                      <strong>
                        {hasShots
                          ? `${displayShots.length} 个`
                          : analysisBusy
                            ? "等待结果"
                            : "—"}
                      </strong>
                    </div>
                    <div className="creation-replica-stat">
                      <span>末次拆解</span>
                      <strong
                        title={hasShots ? analysisVersionCreatedAt : undefined}
                      >
                        {hasShots
                          ? analysisCreatedLabel
                          : analysisBusy
                            ? "完成后更新"
                            : "—"}
                      </strong>
                    </div>
                  </div>
                  <div className="creation-upload-row">
                    <Button
                      variant="primary"
                      disabled={
                        readOnly ||
                        analysisBusy ||
                        firstFrameBusy ||
                        awaitingAnalysisHistory
                      }
                      onClick={() => void startAnalysis()}
                    >
                      {analysisBusy
                        ? "AI 拆解进行中…"
                        : completedAnalysis
                          ? "重新读取拆解结果"
                          : displayShots.length > 0
                            ? "重新拆解"
                            : "启动 AI 拆解"}
                    </Button>
                    {/* 换源 / 重来可在拆解期间使用；云端取消需另行确认，
                        只有拆解按钮自身禁用以防重复提交。 */}
                    <Button
                      disabled={readOnly}
                      variant="outline"
                      onClick={() => uploadInputRef.current?.click()}
                    >
                      更换来源视频
                    </Button>
                    <Button
                      disabled={readOnly}
                      variant="quiet"
                      onClick={startFreshReplica}
                    >
                      开始新的复刻
                    </Button>
                  </div>
                  {historyOpen ? (
                    <StudioDialog
                      title="拆解历史"
                      onClose={() => setHistoryOpen(false)}
                    >
                      {historyError ? (
                        <p className="oral-dialog-intro">{historyError}</p>
                      ) : null}
                      {historyLoading ? (
                        <p className="oral-dialog-intro">正在读取拆解历史…</p>
                      ) : historyItems.length === 0 ? (
                        <p className="oral-dialog-intro">
                          本项目还没有拆解记录；点「启动 AI 拆解」生成第一次。
                        </p>
                      ) : (
                        <ul className="analysis-history-list">
                          {historyItems.map((item) => (
                            <li key={item.id}>
                              <span className="analysis-history-meta">
                                第 {item.version_number} 版 ·{" "}
                                {new Date(item.created_at).toLocaleString(
                                  "zh-CN",
                                )}
                              </span>
                              <Button
                                variant="outline"
                                disabled={loadingVersionId === item.id}
                                onClick={() =>
                                  void loadAnalysisVersion(item.id)
                                }
                              >
                                {loadingVersionId === item.id
                                  ? "载入中…"
                                  : "载入此版本"}
                              </Button>
                            </li>
                          ))}
                        </ul>
                      )}
                    </StudioDialog>
                  ) : null}
                  {dedupeDialogOpen ? (
                    <StudioDialog
                      title="已有拆解结果"
                      onClose={() => setDedupeDialogOpen(false)}
                    >
                      <div className="oral-upload-panel">
                        <p className="oral-dialog-intro">
                          该参考视频已有拆解结果
                          {analysisCreatedLabel &&
                            `（末次拆解 ${analysisCreatedLabel}）`}
                          ，共 {displayShots.length}{" "}
                          个镜头。建议优先复用现有结果。
                          重新拆解将按实际调用计费，已生成的首帧可在核对后复用。
                        </p>
                        <div className="oral-dialog-actions">
                          <Button
                            variant="quiet"
                            onClick={() => setDedupeDialogOpen(false)}
                          >
                            取消
                          </Button>
                          <Button
                            variant="primary"
                            onClick={() => {
                              setDedupeDialogOpen(false);
                              notify(
                                "已复用现有拆解结果，可直接核对分镜与文案。",
                              );
                            }}
                          >
                            复用现有结果
                          </Button>
                          <Button
                            variant="outline"
                            onClick={() => {
                              setDedupeDialogOpen(false);
                              void startAnalysis({ skipDedupe: true });
                            }}
                          >
                            重新拆解
                          </Button>
                        </div>
                      </div>
                    </StudioDialog>
                  ) : null}
                  {restoreBusy && (
                    <Hint>正在读取已保存的分镜、文案和 Prompt…</Hint>
                  )}
                  {analysisPhase && (
                    <ReplicaAnalysisProgress
                      elapsed={analysisElapsed}
                      phase={analysisPhase}
                    />
                  )}
                  {analysisError && (
                    <div className="creation-inline-error" role="alert">
                      {analysisError}
                    </div>
                  )}
                  {restoreError && (
                    <div className="creation-inline-error" role="alert">
                      <span>{restoreError}</span>
                      <Button
                        variant="outline"
                        onClick={() => {
                          if (project) void restoreSavedProject(project, true);
                        }}
                      >
                        重试读取历史分镜
                      </Button>
                    </div>
                  )}
                </Panel>
              </ReplicaMediaRow>
              {hasShots && (
                <Panel className="creation-shot-list">
                  <div className="creation-panel-title-row">
                    <span className="creation-shot-list-title">
                      分镜表 · {displayShots.length} 个镜头
                      {sourceDuration > 0 ? (
                        <small>时间轴 0.0–{sourceDuration.toFixed(1)} 秒</small>
                      ) : null}
                    </span>
                    <span className="creation-shot-list-actions">
                      {/* 有已保存版本且无未保存改动，才算「已保存为自定义」。 */}
                      {!shotsDirty && shotCardVersionId ? (
                        <small>已保存为自定义 ✓</small>
                      ) : null}
                      <Button
                        disabled={displayShots.length === 0}
                        onClick={() => void copyShotTable()}
                        variant="outline"
                      >
                        复制分镜表
                      </Button>
                      <Button
                        disabled={
                          readOnly ||
                          savingShots ||
                          (!shotsDirty &&
                            !storyboardReview &&
                            pendingShotIssues.length === 0)
                        }
                        onClick={() => void saveShotEdits()}
                        variant="outline"
                      >
                        {savingShots
                          ? "保存中…"
                          : storyboardReview
                            ? "保存分镜"
                            : "保存为自定义"}
                      </Button>
                    </span>
                  </div>
                  {shotSaveError ? (
                    <p className="settings-error" role="alert">
                      {shotSaveError}
                    </p>
                  ) : null}
                  <SourceReviewNotice review={sourceReview} />
                  <details
                    className="creation-shot-details"
                    open={
                      (!review && hasShots) ||
                      analysisStatus === "SUCCEEDED" ||
                      pendingShotIssues.length > 0
                        ? true
                        : undefined
                    }
                  >
                    <summary>展开编辑完整分镜</summary>
                    <ShotCardEditor
                      shots={displayShots}
                      issues={pendingShotIssues}
                      readOnly={readOnly || savingShots}
                      onChange={(index, shot) => updateShot(index, shot)}
                    />
                  </details>
                </Panel>
              )}
            </>
          )}
        </section>
        <section className="creation-workflow-section" id="replica-step-2">
          <h2>2 首帧置换</h2>
          {project && analysisAvailable ? (
            <ReplicaFirstFrameSection
              project={project}
              analysisBusy={analysisBusy}
              analysisVersionId={analysisVersionId}
              currentShotCardVersionId={shotCardVersionId}
              firstFrameBusy={firstFrameBusy}
              firstShotWindow={firstShotWindow}
              onFirstFrameBusyChange={setFirstFrameBusy}
              ratio={firstFramePreviewRatio}
              savedOpening={openingBlockedReason ? undefined : savedOpening}
              openingBlockedReason={openingBlockedReason}
              storyboardBlockedReason={shotIssueReason}
              videoDurationSeconds={referenceVideoDuration || null}
            />
          ) : (
            <Panel className="creation-empty-workspace">
              <Empty
                title={analysisBusy ? "等待视频拆解完成" : "先完成视频拆解"}
                description={
                  project
                    ? "拆解完成后将在这里提取源画面并置换首帧。"
                    : "请在第 1 步上传参考视频或选择已有项目。"
                }
                action={
                  <Button
                    variant="outline"
                    onClick={() => scrollToReplicaStep("replica-step-1")}
                  >
                    返回视频拆解
                  </Button>
                }
              />
            </Panel>
          )}
        </section>
        <section className="creation-workflow-section" id="replica-step-3">
          <h2>3 文案与生成</h2>
          {!narrationAvailable || !state.draft.firstFrameId ? (
            <ReplicaPreflightChecklist checks={workflowChecks} />
          ) : null}
          {!narrationAvailable ? (
            <div className="creation-upload-row">
              <Hint>
                {project
                  ? "拆解完成后可查看口播文案。确认首帧后可合成最终提示词。"
                  : "先导入参考视频。拆解完成后可编辑口播文案。"}
              </Hint>
              <Button
                variant="outline"
                onClick={() => scrollToReplicaStep("replica-step-1")}
              >
                返回视频拆解
              </Button>
            </div>
          ) : (
            <>
              <ReplicaMediaRow ratio={firstFramePreviewRatio}>
                <Panel className="creation-final-preview">
                  <div className="creation-panel-title-row">
                    <span>已选首帧</span>
                  </div>
                  <div className="media-frame">
                    <Media
                      asset={selectedFirstFrame}
                      alt="已选首帧"
                      aspectRatio="adaptive"
                      className="creation-final-preview__media"
                      onAspectRatioChange={(ratio) => {
                        setFirstFrameRatio({
                          source: firstFrameMediaKey,
                          ratio,
                        });
                        alignDraftRatio(ratio);
                      }}
                    />
                  </div>
                </Panel>
                <div className="creation-final-copy">
                  <ReplicaNarration
                    referenceAssetId={project?.reference_asset_id ?? undefined}
                    referencePending={Boolean(missingProjectId && !lookup)}
                  />
                </div>
              </ReplicaMediaRow>
              {/* 最终提示词独立成横向整宽框：首帧与口播先齐平排布，提示词
                在其下方整宽展示；上游变化但未重新合成时在标题行给出显性
                标记，避免"上游变了、正文还是旧稿"的静默错位。 */}
              {/* 提示词渲染与「合成」是两条独立的可用性：拆解完成即有文案可看，
                但必须选定首帧才能合成，故门禁分开判定。 */}
              {state.draft.firstFrameId || promptText ? (
                <Panel className="creation-prompt-output">
                  <div className="creation-panel-title-row">
                    <span>最终提示词</span>
                    {displayShots.length === 0 ? (
                      <small>确认文案与首帧后合成</small>
                    ) : promptText && !finalReady ? (
                      <small>上游已变化，请重新合成</small>
                    ) : null}
                  </div>
                  {/* 单一文本框：展示与编辑合一，不再另设只读渲染与折叠编辑框。
                      无首帧时也展示（配合占位提示），有首帧后才出现合成控件。 */}
                  <PromptEditor
                    label="最终提示词"
                    readOnly={readOnly}
                    optimizationDisabled={review}
                    scope={`${user.id}:${state.draft.projectId ?? ""}`}
                    context={{
                      route: "replica",
                      project_id: state.draft.projectId,
                      source_asset_id: state.draft.sourceAssetId,
                      shot_card_version_id: shotCardVersionId,
                      script_version_id: finalSnapshot?.scriptVersionId,
                      first_frame_asset_id: state.draft.firstFrameId,
                      duration_seconds: replicaDuration,
                      ratio: state.draft.ratio as GenerationRatio,
                    }}
                    rows={12}
                    value={promptText}
                    onChange={(text) => {
                      compiledPromptRef.current = false;
                      setPromptText(text);
                      promptTextRef.current = text;
                      promptEditedRef.current = true;
                      promptTypedThisMountRef.current = true;
                      promptEditVersionRef.current += 1;
                      patchDraft({
                        prompt: text,
                        promptEdited: true,
                      });
                    }}
                    placeholder="确认文案和新首帧后合成最终提示词。"
                  />
                  {state.draft.firstFrameId ? (
                    <ReplicaFinalPromptControls
                      key={finalInput.projectId}
                      input={finalInput}
                      sourceDuration={sourceDuration}
                      sourceFrameTimestamp={
                        state.draft.sourceFrameTimestampSeconds
                      }
                      firstShotWindow={firstShotWindow}
                      showScriptPreview={false}
                      scriptConfirmed={state.draft.script.confirmed}
                      upstreamChecks={[
                        analysisCheck,
                        shotSaveCheck,
                        shotIssueCheck,
                      ]}
                      value={promptText}
                      snapshot={finalSnapshot}
                      onPrepared={(snapshot) => {
                        // 改开场或时间线仅清除快照，不会把手写正文变成合成稿。
                        if (snapshot)
                          compiledPromptRef.current = matchesCompiledPrompt(
                            promptTextRef.current,
                            snapshot,
                          );
                        applyFinalSnapshot(snapshot);
                      }}
                      readOnly={readOnly || review}
                      restoreEnabled={!review}
                      onChange={(text) => {
                        compiledPromptRef.current = false;
                        setPromptText(text);
                        promptTextRef.current = text;
                        promptEditedRef.current = true;
                        promptTypedThisMountRef.current = true;
                        promptEditVersionRef.current += 1;
                        patchDraft({ prompt: text, promptEdited: true });
                      }}
                    />
                  ) : (
                    missingFirstFrameHint
                  )}
                  <div className="creation-upload-row">
                    {promptNameOpen ? (
                      <>
                        <input
                          aria-label="自定义提示词名称"
                          className="creation-project-select"
                          disabled={readOnly || review}
                          onChange={(event) =>
                            setPromptName(event.target.value)
                          }
                          placeholder="提示词名称"
                          value={promptName}
                        />
                        <Button
                          disabled={readOnly || review || savingPrompt}
                          onClick={() => void saveAsCustomPrompt(promptName)}
                          variant="primary"
                        >
                          {savingPrompt ? "保存中…" : "确认保存"}
                        </Button>
                        <Button
                          onClick={() => setPromptNameOpen(false)}
                          variant="quiet"
                        >
                          取消
                        </Button>
                      </>
                    ) : (
                      <>
                        <Button
                          disabled={readOnly || review}
                          onClick={() => setPromptNameOpen(true)}
                          variant="outline"
                        >
                          保存为自定义提示词
                        </Button>
                        <Button
                          disabled={
                            readOnly || review || savingPrompt || !promptText
                          }
                          onClick={() => void saveAsCustomPrompt("")}
                          variant="outline"
                        >
                          {savingPrompt ? "保存中…" : "存入我的提示词"}
                        </Button>
                        {/* ⑧ 主次分层：右组携带就绪徽标，「去 AI 视频创作」是唯一主按钮。 */}
                        <span className="creation-prompt-actions">
                          {finalReady ? (
                            <span className="creation-final-badge">
                              ✓ 已就绪 · 上游一致
                            </span>
                          ) : (
                            // S3 门禁的可见原因：禁用按钮的原生 title 在触屏与
                            // 键盘操作下不可达，补一个与 title 同源的提示，
                            // 并用 aria-describedby 关联到按钮。
                            <span
                              className="creation-final-badge is-pending"
                              id="replica-final-gate-hint"
                            >
                              请先合成最终提示词，并确保与当前设置一致。
                            </span>
                          )}
                          <Button
                            aria-describedby={
                              finalReady ? undefined : "replica-final-gate-hint"
                            }
                            disabled={readOnly || review || !finalReady}
                            onClick={goToVideoCreation}
                            title={
                              finalReady
                                ? undefined
                                : "请先合成最终提示词，并确保与当前设置一致。"
                            }
                            variant="primary"
                          >
                            去 AI 视频创作
                          </Button>
                        </span>
                      </>
                    )}
                  </div>
                </Panel>
              ) : (
                missingFirstFrameHint
              )}
            </>
          )}
        </section>
      </div>
      <input
        accept="video/mp4,video/quicktime"
        aria-label="上传参考视频"
        hidden
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) void handleUpload(file);
          event.target.value = "";
        }}
        ref={uploadInputRef}
        type="file"
      />
    </section>
  );
}

function ReplicaFirstFrameSection({
  project,
  analysisBusy,
  analysisVersionId,
  currentShotCardVersionId,
  firstFrameBusy,
  firstShotWindow,
  onFirstFrameBusyChange,
  ratio,
  savedOpening,
  openingBlockedReason,
  storyboardBlockedReason,
  videoDurationSeconds,
}: {
  project: Project;
  analysisBusy: boolean;
  analysisVersionId?: string;
  currentShotCardVersionId?: string;
  firstFrameBusy: boolean;
  // 分镜第一镜头的时间窗，由页面算好传入：选帧面板按它推荐，出图前也按它判断
  // 所选画面能否套用第一镜头的人物描述。
  firstShotWindow: OpeningShotWindow | null;
  onFirstFrameBusyChange: (busy: boolean) => void;
  savedOpening?: { versionId: string; shot: ShotCard };
  openingBlockedReason?: string;
  /** 分镜还有待确认事项时由页面给出原因；重新拆解进行中让位给拆解提示。 */
  storyboardBlockedReason?: string;
  /** 首帧素材宽高比，供媒体行推算左栏宽度；未知时为 9:16。 */
  ratio: number;
  videoDurationSeconds: number | null;
}) {
  const { state, data, review, patchDraft, notify, updateData, user } =
    useStudio();
  const readOnly = user.role === "auditor";
  const [characterSelection, setCharacterSelection] =
    useState<ProjectMainCharacter | null>(null);
  const [sourceFrameSelection, setSourceFrameSelection] =
    useState<AnalysisVersion | null>(null);
  const [referenceSelection, setReferenceSelection] =
    useState<CharacterReferenceSelection | null>(null);
  const [referenceError, setReferenceError] = useState("");
  const [referenceMatching, setReferenceMatching] = useState(false);
  const [referenceMatchRevision, setReferenceMatchRevision] = useState(0);
  const [referenceInputRevision, setReferenceInputRevision] = useState(0);
  const [firstFrameSelection, setFirstFrameSelection] =
    useState<AnalysisVersion | null>(null);
  const [sourceFrameBusy, setSourceFrameBusy] = useState(false);
  const [sourceFrameRefreshToken, setSourceFrameRefreshToken] = useState(0);
  const referenceMatchInFlightRef = useRef<string | undefined>(undefined);
  const referenceRetryScheduledRef = useRef(false);
  const readOnlyRef = useRef(readOnly);
  readOnlyRef.current = readOnly;
  const characterVersionIdRef = useRef<string | null | undefined>(undefined);
  const sourceFrameSelectionIdRef = useRef<string | undefined>(undefined);
  const referenceMatchPromiseRef = useRef<
    | {
        key: string;
        promise: ReturnType<typeof selectCharacterReferences>;
      }
    | undefined
  >(undefined);
  // patchDraft 每次壳层渲染都是新引用，effect 依赖一律走 ref，避免无限置位循环。
  const patchDraftRef = useRef(patchDraft);
  patchDraftRef.current = patchDraft;
  const notifyRef = useRef(notify);
  notifyRef.current = notify;
  const updateDataRef = useRef(updateData);
  updateDataRef.current = updateData;
  const draftRef = useRef(state.draft);
  draftRef.current = state.draft;
  const confirmedSelectionKeyRef = useRef<string | undefined>(undefined);
  const previousProjectIdRef = useRef<string | undefined>(undefined);
  const projectEffectMountedRef = useRef(false);
  /** 草稿素材补取的世代号：换项目或重选首帧后，旧请求的结果都作废。 */
  const draftMaterialsRequestRef = useRef(0);

  const firstFrameAssetId = firstFrameSelection
    ? (readFirstFrameSelectionPayload(firstFrameSelection)
        ?.first_frame_asset_id ?? null)
    : null;

  const clearConfirmedFirstFrame = useCallback(() => {
    if (readOnlyRef.current) return;
    confirmedSelectionKeyRef.current = undefined;
    draftMaterialsRequestRef.current += 1;
    patchDraftRef.current({
      firstFrameId: undefined,
      firstFrameSelectionVersionId: undefined,
      frameConfirmed: false,
    } as Partial<StudioDraft>);
  }, []);

  const projectId = project.id;
  const referenceAssetId =
    project.reference_asset_id ?? state.draft.sourceAssetId ?? null;
  // 这个项目最近一条一键记录在受理时冻结的角色版本。一键要到首帧阶段才把角色写
  // 到项目上，在拆解阶段失败的管线从没写过；手动页拿它沿用，以库为准——刷新或
  // 隔天从项目列表再进来都一样。查不到或查询失败就当没有，客户照常手选。人物
  // 面板不等这次查询：先照常恢复项目上的角色，查到沿用版本后再认。审核演示工作台
  // 只展示静态样例，不为样例项目号发这次请求。
  const [characterLookup, setCharacterLookup] = useState<{
    projectId: string;
    characterVersionId?: string;
  } | null>(null);
  useEffect(() => {
    if (review) return;
    let active = true;
    listReplicaPipelines({ limit: 1, projectId })
      .then((page) => {
        if (!active) {
          return;
        }
        setCharacterLookup({
          projectId,
          characterVersionId: page.items[0]?.characterVersionId,
        });
      })
      .catch(() => {
        if (active) {
          setCharacterLookup({ projectId });
        }
      });
    return () => {
      active = false;
    };
  }, [projectId, review]);
  const previousAnalysisRef = useRef({ projectId, analysisVersionId });
  // 在浏览器绘制新分镜前撤销旧确认，避免短暂展示上一版的就绪状态。
  useLayoutEffect(() => {
    const previous = previousAnalysisRef.current;
    previousAnalysisRef.current = { projectId, analysisVersionId };
    // 同一项目换了拆解版本时，原取帧点和人物仍可使用；首帧要等新版本校验。
    // 首次恢复从未知变为已知，不应清空已恢复的有效确认。
    if (
      previous.projectId !== projectId ||
      !previous.analysisVersionId ||
      !analysisVersionId ||
      previous.analysisVersionId === analysisVersionId
    )
      return;
    setFirstFrameSelection(null);
    clearConfirmedFirstFrame();
  }, [projectId, analysisVersionId, clearConfirmedFirstFrame]);
  // 换项目时重置全部下游状态与草稿中的旧首帧。
  useEffect(() => {
    const projectChanged =
      projectEffectMountedRef.current &&
      previousProjectIdRef.current !== projectId;
    projectEffectMountedRef.current = true;
    previousProjectIdRef.current = projectId;
    setCharacterSelection(null);
    setSourceFrameSelection(null);
    setReferenceSelection(null);
    setFirstFrameSelection(null);
    setReferenceError("");
    setReferenceMatching(false);
    referenceMatchInFlightRef.current = undefined;
    referenceRetryScheduledRef.current = false;
    characterVersionIdRef.current = undefined;
    sourceFrameSelectionIdRef.current = undefined;
    confirmedSelectionKeyRef.current = undefined;
    draftMaterialsRequestRef.current += 1;
    if (projectChanged && projectId && !review && !readOnlyRef.current) {
      patchDraftRef.current({
        firstFrameId: undefined,
        firstFrameSelectionVersionId: undefined,
        sourceFrameSelectionVersionId: undefined,
        sourceFrameTimestampSeconds: undefined,
        frameConfirmed: false,
      } as Partial<StudioDraft>);
    }
  }, [projectId, review]);

  const characterVersionId = characterSelection?.character_version_id ?? "";
  const sourceFrameSelectionId = sourceFrameSelection?.id ?? "";
  const timestamp = sourceFrameTimestamp(sourceFrameSelection);
  // 手动选择的后段帧仍使用开场衔接，不能套用第一镜头的人物描述；第一镜头之外的画面
  // 同理，哪怕它还在开场容差内（合成时服务端会要求补开场衔接）。
  const isOpening = isOpeningFrame(timestamp, firstShotWindow);
  const openingVersionId =
    savedOpening &&
    isOpening &&
    timestamp >= savedOpening.shot.start_time &&
    timestamp < savedOpening.shot.end_time
      ? savedOpening.versionId
      : undefined;
  const referenceSelectionId = referenceSelection?.id ?? "";

  // 人物参考自动匹配：仅业务输入或明确重试变化时重新请求。
  useEffect(() => {
    if (
      review ||
      readOnly ||
      !projectId ||
      !characterVersionId ||
      !sourceFrameSelectionId ||
      referenceSelectionId
    ) {
      setReferenceMatching(false);
      referenceRetryScheduledRef.current = false;
      return;
    }
    const matchKey = `${projectId}:${characterVersionId}:${sourceFrameSelectionId}`;
    const requestKey = `${matchKey}:${referenceInputRevision}:${referenceMatchRevision}`;
    let active = true;
    referenceMatchInFlightRef.current = requestKey;
    setReferenceMatching(true);
    const existing = referenceMatchPromiseRef.current;
    const promise =
      existing?.key === requestKey
        ? existing.promise
        : selectCharacterReferences(projectId, {
            character_version_id: characterVersionId,
            source_frame_selection_version_id: sourceFrameSelectionId,
          });
    referenceMatchPromiseRef.current = { key: requestKey, promise };
    promise
      .then((selection) => {
        if (active) {
          setReferenceSelection(selection);
          setReferenceError("");
        }
      })
      .catch((cause: unknown) => {
        if (active) {
          setReferenceError(
            cause instanceof Error ? cause.message : "自动匹配人物参考失败。",
          );
        }
      })
      .finally(() => {
        if (!active) return;
        if (referenceMatchInFlightRef.current === requestKey)
          referenceMatchInFlightRef.current = undefined;
        referenceRetryScheduledRef.current = false;
        setReferenceMatching(false);
      });
    return () => {
      active = false;
      if (referenceMatchInFlightRef.current === requestKey) {
        referenceMatchInFlightRef.current = undefined;
        referenceRetryScheduledRef.current = false;
      }
    };
  }, [
    review,
    readOnly,
    projectId,
    characterVersionId,
    sourceFrameSelectionId,
    referenceSelectionId,
    referenceInputRevision,
    referenceMatchRevision,
  ]);

  // 叶子组件的 effect 依赖回调身份：必须 useCallback 保持稳定，否则引发重取风暴。
  const handleCharacterChange = useCallback(
    (selection: ProjectMainCharacter | null) => {
      const nextVersionId = selection?.character_version_id;
      if (characterVersionIdRef.current === nextVersionId) return;
      characterVersionIdRef.current = nextVersionId;
      setCharacterSelection(selection);
      setReferenceInputRevision((revision) => revision + 1);
      setReferenceSelection(null);
      setReferenceError("");
      setFirstFrameSelection(null);
      clearConfirmedFirstFrame();
    },
    [clearConfirmedFirstFrame],
  );

  const handleSourceFrameRefresh = useCallback(() => {
    setSourceFrameRefreshToken((token) => token + 1);
  }, []);

  const handleSourceFrameChange = useCallback(
    (selection: AnalysisVersion | null) => {
      const nextSelectionId = selection?.id;
      if (sourceFrameSelectionIdRef.current === nextSelectionId) return;
      sourceFrameSelectionIdRef.current = nextSelectionId;
      setSourceFrameSelection(selection);
      if (!readOnlyRef.current) {
        patchDraftRef.current({
          sourceFrameSelectionVersionId: nextSelectionId,
          sourceFrameTimestampSeconds: sourceFrameTimestamp(selection),
        });
      }
      setReferenceInputRevision((revision) => revision + 1);
      setReferenceSelection(null);
      setReferenceError("");
      setFirstFrameSelection(null);
      clearConfirmedFirstFrame();
    },
    [clearConfirmedFirstFrame],
  );

  const handleFirstFrameChange = useCallback(
    (selection: AnalysisVersion | null) => {
      setFirstFrameSelection(selection);
      if (readOnlyRef.current) return;
      if (!selection) {
        clearConfirmedFirstFrame();
        return;
      }
      const assetId =
        readFirstFrameSelectionPayload(selection)?.first_frame_asset_id;
      if (!assetId) {
        clearConfirmedFirstFrame();
        return;
      }
      const selectionKey = `${selection.id}:${assetId}`;
      if (confirmedSelectionKeyRef.current === selectionKey) return;
      confirmedSelectionKeyRef.current = selectionKey;
      const firstFramePatch = {
        firstFrameId: assetId,
        firstFrameSelectionVersionId: selection.id,
        frameConfirmed: true,
      };
      patchDraftRef.current(firstFramePatch);
      // 确认首帧此前只写了 id，asset 从未注册进 data.assets，「已选首帧」与左栏就
      // 永远取不到图。复用草稿素材读取（会解析 firstFrameId 并取签名地址）补上，
      // 按 id 合并以免覆盖已有地址。
      const requestId = ++draftMaterialsRequestRef.current;
      void loadDraftMaterials({ ...draftRef.current, ...firstFramePatch })
        .then((loaded) => {
          if (draftMaterialsRequestRef.current !== requestId) return;
          if (!loaded.assets.length) return;
          updateDataRef.current((current) => ({
            ...current,
            assets: mergeStudioAssets(current.assets, loaded.assets),
          }));
        })
        .catch(() => {
          // 过期请求的失败与当前首帧无关，弹提示会把用户误导去重选一次。
          if (draftMaterialsRequestRef.current !== requestId) return;
          // 已确认的首帧不因取图失败回滚；下次进页面或重选首帧会再取一次。
          notifyRef.current("首帧预览暂时加载失败，重新选择首帧可重试。");
        });
    },
    [clearConfirmedFirstFrame],
  );

  const retryReferenceMatch = () => {
    if (
      readOnly ||
      referenceMatching ||
      referenceMatchInFlightRef.current ||
      referenceRetryScheduledRef.current
    )
      return;
    referenceRetryScheduledRef.current = true;
    setReferenceError("");
    setReferenceMatchRevision((revision) => revision + 1);
  };

  const reviewOriginal =
    findAsset(data.assets, state.draft.sourceAssetId) ??
    data.assets.find((asset) => asset.name.includes("原始画面"));
  const reviewScene =
    findAsset(data.assets, state.draft.imageId) ??
    data.assets.find((asset) => asset.group === "人物照片");
  const reviewSceneOptions = data.people.flatMap((person) =>
    data.assets
      .filter(
        (asset) =>
          asset.kind === "image" &&
          asset.personId === person.id &&
          asset.source === "人物库场景造型" &&
          !asset.composite,
      )
      .map((asset) => ({
        id: asset.id,
        label: `${person.name}·${asset.name.replace(/\.[^.]+$/, "")}`,
      })),
  );
  const reviewCandidates = [
    {
      id: "confirmed",
      asset: findAsset(data.assets, state.draft.firstFrameId),
    },
    { id: "scene", asset: reviewScene },
    {
      id: "reference",
      asset:
        data.assets.find((asset) => asset.group === "参考素材") ??
        reviewOriginal,
    },
  ];

  return (
    <div className="creation-replacement">
      {review ? (
        <>
          <Hint>审核示例 · 只读</Hint>
          {/* 审核示例必须与生产分支同构（三带 + .media-frame），否则复刻页在
              审核入口下的真实布局无法被验证；这里只把真实组件换成静态示例数据。 */}
          <Panel className="creation-replacement-source">
            <div className="creation-panel-title-row">
              <span>源画面</span>
            </div>
            <div className="media-frame">
              <Media
                asset={reviewOriginal}
                alt="审核示例原画面"
                aspectRatio="adaptive"
              />
            </div>
          </Panel>
          {/* 与生产分支同构：两栏媒体框都钉成参考视频画幅，不再跟随素材比例。 */}
          <ReplicaMediaRow
            className="media-row--scene"
            minHeight={SCENE_ROW_MIN_HEIGHT}
            ratio={ratio}
          >
            <Panel
              className="creation-replacement-step banded"
              style={panelRatioStyle(ratio)}
            >
              <div className="creation-panel-title-row">
                <span>场景形象</span>
              </div>
              <section className="flow-character-row flow-character-row--banded">
                <div className="band-ctrl">
                  <select
                    aria-label="人物场景形象"
                    className="creation-project-select"
                    disabled
                    value={reviewScene?.id ?? ""}
                  >
                    {reviewSceneOptions.map((option) => (
                      <option key={option.id} value={option.id}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="media-frame">
                  <Media
                    asset={reviewScene}
                    alt="审核示例场景图"
                    aspectRatio="adaptive"
                  />
                </div>
                <div className="band-act" />
              </section>
            </Panel>
            <Panel
              className="creation-replacement-step banded"
              style={panelRatioStyle(ratio)}
            >
              <div className="creation-panel-title-row">
                <span>置换首帧</span>
              </div>
              <section className="first-frame-selection first-frame-selection--compact first-frame-selection--banded">
                {/* 首个子元素必须是标题块：creation.css 用它做视觉隐藏，
                    同时把它排除在带布局之外，示例这里也要保持同构。 */}
                <div>
                  <h3 id="first-frame-title">人物置换首帧</h3>
                </div>
                <div className="band-ctrl">
                  <select
                    aria-label="画面比例"
                    className="creation-project-select"
                    disabled
                    value="9:16"
                  >
                    <option value="9:16">9:16 竖屏</option>
                  </select>
                </div>
                <div className="first-frame-media-band">
                  <div className="media-frame">
                    <Media
                      asset={reviewCandidates[0]?.asset}
                      alt="审核示例候选 1"
                      aspectRatio="adaptive"
                    />
                  </div>
                  <div className="creation-review-candidates">
                    {reviewCandidates.map(({ id, asset }, index) => (
                      <figure key={id}>
                        <Media
                          asset={asset}
                          alt={`审核示例候选 ${index + 1}`}
                          aspectRatio="adaptive"
                        />
                        <figcaption>候选 {index + 1}</figcaption>
                      </figure>
                    ))}
                  </div>
                </div>
                <div className="band-act center">
                  <span className="status-note">审核示例</span>
                </div>
              </section>
            </Panel>
          </ReplicaMediaRow>
        </>
      ) : (
        <>
          {/* 源画面自带三个候选帧与取帧工具，独占一行横排，不再挤在置换首帧左栏。
              面板注入参考视频画幅：卡片带里的当前画面与候选帧按同一形状取盒。 */}
          <Panel
            className="creation-replacement-source"
            style={panelRatioStyle(ratio)}
          >
            <div className="creation-panel-title-row">
              <span>源画面</span>
            </div>
            {firstFrameBusy && (
              <Hint>首帧正在生成，完成后可以更换源画面或重新拆解。</Hint>
            )}
            <fieldset
              disabled={firstFrameBusy}
              style={{ display: "contents" }}
              aria-label="源画面取帧与确认"
            >
              <SourceFrameSelection
                candidatesAlwaysVisible
                firstShotWindow={firstShotWindow}
                onProcessingChange={setSourceFrameBusy}
                onSelectionChange={handleSourceFrameChange}
                projectId={projectId}
                readOnly={readOnly}
                referenceAssetId={referenceAssetId}
                refreshToken={sourceFrameRefreshToken}
                simplified
                videoDurationSeconds={videoDurationSeconds}
              />
            </fieldset>
          </Panel>
          {/* 两栏媒体框统一按参考视频画幅取形状：场景图不再跟随素材自身比例
              （竖长细条），与首帧一栏同形；行与面板取同一比例，列宽推导
              与框体高度上限同源。 */}
          <ReplicaMediaRow
            className="media-row--scene"
            minHeight={SCENE_ROW_MIN_HEIGHT}
            ratio={ratio}
          >
            <Panel
              className="creation-replacement-step banded"
              style={panelRatioStyle(ratio)}
            >
              <div className="creation-panel-title-row">
                <span>场景形象</span>
              </div>
              <CharacterSelection
                banded
                onVersionChange={handleCharacterChange}
                preferredVersionId={
                  characterLookup?.projectId === projectId
                    ? characterLookup.characterVersionId
                    : undefined
                }
                projectId={projectId}
                readOnly={readOnly}
                sceneOnly
                variant="inline"
              />
            </Panel>
            <Panel
              className="creation-replacement-step banded"
              style={panelRatioStyle(ratio)}
            >
              <div className="creation-panel-title-row">
                <span>置换首帧</span>
              </div>
              {sourceFrameSelection ? (
                <FirstFrameSelection
                  analysisVersionId={analysisVersionId}
                  currentShotCardVersionId={currentShotCardVersionId}
                  banded
                  onBusyChange={onFirstFrameBusyChange}
                  onSelectionChange={handleFirstFrameChange}
                  onSourceFrameRefresh={handleSourceFrameRefresh}
                  projectId={projectId}
                  readOnly={readOnly}
                  referenceSelection={referenceSelection}
                  shotCardVersionId={openingVersionId}
                  generationBlockedReason={
                    analysisBusy
                      ? "视频正在拆解，请完成后再生成首帧。"
                      : storyboardBlockedReason
                        ? storyboardBlockedReason
                        : sourceFrameBusy
                          ? "源画面正在更新，请完成后再生成首帧。"
                          : isOpening
                            ? openingBlockedReason
                            : undefined
                  }
                  simplified
                  sourceFrameSelectionId={sourceFrameSelection.id}
                />
              ) : (
                <Empty
                  title="等待前置步骤"
                  description="选择场景形象并确认源画面后，即可替换原视频中的人物。"
                />
              )}
              {referenceError ? (
                <>
                  <p className="settings-error" role="alert">
                    {referenceError}
                  </p>
                  <Button
                    disabled={readOnly || referenceMatching}
                    onClick={retryReferenceMatch}
                    variant="outline"
                  >
                    重试匹配人物参考
                  </Button>
                </>
              ) : null}
            </Panel>
          </ReplicaMediaRow>
          <Hint>
            {firstFrameAssetId
              ? "首帧已确认"
              : "选定首帧后，可在下方合成提示词。"}
          </Hint>
        </>
      )}
    </div>
  );
}

export function ReplacementPage() {
  return <ReplicaPage />;
}

const ratios = ["自动", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"];
const assetKindNames: Record<StudioAsset["kind"], string> = {
  image: "图片",
  video: "视频",
  audio: "音频",
};

function ParameterControls() {
  const { state, patchDraft, user, videoCapabilities } = useStudio();
  const readOnly = user.role === "auditor";
  const draft = state.draft;
  // 供应商 ratio 契约（2026-09-19 真实付费核对）：
  //   t2v 不支持 adaptive，隐藏"自动"选项；
  //   i2v/l2v 恒为 adaptive（比例由首帧图片决定），禁用选择器。
  const mode = resolveVideoMode(
    state.page,
    Boolean(draft.firstFrameId),
    Boolean(draft.tailFrameId),
  );
  const frameBased = mode === "i2v" || mode === "l2v";
  const ratioOptions =
    mode === "t2v" ? ratios.filter((r) => r !== "自动") : ratios;
  // 16-30 秒长档：上限由 capabilities 下发（后台价目启用才放开）；2K 恒为 15。
  const durationMax = customerDurationMax(videoCapabilities, draft.resolution);
  // 上限收窄（切到 2K、或后台关闭长档）时把越界草稿钳回合法档位，
  // 避免选择器显示值与实际提交值不一致。
  useEffect(() => {
    if (draft.duration > durationMax) patchDraft({ duration: durationMax });
  }, [draft.duration, durationMax, patchDraft]);
  return (
    <div className="creation-parameters creation-parameters--inline">
      <Field label="分辨率">
        <select
          aria-label="分辨率"
          disabled={readOnly}
          value={draft.resolution}
          onChange={(event) => patchDraft({ resolution: event.target.value })}
        >
          <option value="768P">768P</option>
          <option value="2K">2K</option>
        </select>
      </Field>
      <Field label="时长">
        <select
          aria-label="时长"
          disabled={readOnly}
          value={Math.min(draft.duration, durationMax)}
          onChange={(event) =>
            patchDraft({ duration: Number(event.target.value) })
          }
        >
          {Array.from({ length: durationMax - 3 }, (_, i) => i + 4).map(
            (seconds) => (
              <option key={seconds} value={seconds}>
                {seconds} 秒{seconds > 15 ? "（长档）" : ""}
              </option>
            ),
          )}
        </select>
      </Field>
      <Field label="画面比例">
        {frameBased ? (
          <select aria-label="画面比例" disabled value="自动">
            <option value="自动">自动（首帧决定）</option>
          </select>
        ) : (
          <select
            aria-label="画面比例"
            disabled={readOnly}
            value={ratioOptions.includes(draft.ratio) ? draft.ratio : "9:16"}
            onChange={(event) => patchDraft({ ratio: event.target.value })}
          >
            {ratioOptions.map((ratio) => (
              <option key={ratio} value={ratio}>
                {ratio}
              </option>
            ))}
          </select>
        )}
      </Field>
      {frameBased ? (
        // 四列参数格里放不下整句：说明单独占一行，不再撑成黄色提示块。
        <small className="creation-field-note creation-field-note--row">
          图生视频的画面比例随首帧图片走，无需选择。
        </small>
      ) : null}
      <Field label="生成数量">
        <select
          aria-label="生成数量"
          disabled={readOnly}
          value={draft.count}
          onChange={(event) =>
            patchDraft({ count: Number(event.target.value) })
          }
        >
          {[1, 2, 4].map((count) => (
            <option key={count} value={count}>
              {count} 个
            </option>
          ))}
        </select>
      </Field>
    </div>
  );
}

// 生成等待期的安抚文案：按阶段轮换，降低等待焦虑（不伪造进度）。
const REASSURANCE_COPY = [
  "AI 正在理解你的提示词与画面结构…",
  "视频生成通常需要 1–3 分钟，可以先去处理其他创作。",
  "任务已进入公平队列，关掉页面也不会丢失进度。",
  "生成完成后可以直接在下方预览成片。",
];

const VIDEO_STAGE_LABELS = ["已提交", "排队中", "生成中", "完成"] as const;

function videoStageIndex(status: StudioTask["status"]): number {
  if (status === "queued") return 1;
  if (status === "running") return 2;
  if (status === "completed") return 3;
  return 0;
}

function formatElapsed(from: string): string {
  // 只给无时区的服务端 UTC 文本补 Z，保留 ISO 时间已有的偏移量。
  const normalized = from.replace(" ", "T").replace(/([+-]\d{2})$/, "$1:00");
  const started = new Date(
    /(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized) ? normalized : `${normalized}Z`,
  ).getTime();
  if (Number.isNaN(started)) return "";
  const seconds = Math.max(0, Math.round((Date.now() - started) / 1000));
  const minutes = Math.floor(seconds / 60);
  return minutes > 0 ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
}

/** 生成等待视图：阶段时间线 + 进度百分比 + 轮换安抚文案。 */
function VideoProgressView({
  task,
  poster,
}: {
  task: StudioTask;
  /** 首帧画面：生成期间当背景，避免整块面板只有一行进度显得空。 */
  poster?: ReactNode;
}) {
  const [copyIndex, setCopyIndex] = useState(0);
  const [, setTick] = useState(0);
  const deliverable = (task.deliverableCount ?? 0) > 0;
  // 部分完成、或待核对但已有成功成片的批次按「已出片」展示，不能整批说成失败。
  const failed =
    task.status === "failed" || (task.status === "uncertain" && !deliverable);
  const partial =
    task.status === "partial" || (task.status === "uncertain" && deliverable);
  const completed = task.status === "completed" || partial;
  const cancelled = task.status === "cancelled";

  useEffect(() => {
    if (failed || completed || cancelled) return;
    const timer = window.setInterval(() => {
      setCopyIndex((value) => (value + 1) % REASSURANCE_COPY.length);
      setTick((value) => value + 1);
    }, 6000);
    return () => window.clearInterval(timer);
  }, [failed, completed, cancelled]);

  if (cancelled) {
    const note = cancelledTaskCreditsNote(task);
    return (
      <div className="creation-progress" role="status">
        <div className="creation-progress-headline">任务已取消</div>
        {note ? (
          <p className={`creation-progress-credits is-${note.tone}`}>
            {note.text}
          </p>
        ) : (
          <p className="creation-progress-copy">
            本次任务已结束，计费结果可在消费记录中查看。
          </p>
        )}
      </div>
    );
  }

  if (failed) {
    const note = failedTaskCreditsNote(task);
    return (
      <div className="creation-progress failed" role="alert">
        <div className="creation-progress-headline">
          生成未完成{task.status === "uncertain" ? "（状态待确认）" : ""}
        </div>
        <p className={`creation-progress-credits is-${note.tone}`}>
          {note.text}
        </p>
        <Empty
          title="这条视频没有生成成功"
          description="可回到上方调整提示词或素材后重新生成。"
        />
      </div>
    );
  }

  const stageIndex = completed ? 3 : videoStageIndex(task.status);
  const progress = task.progress ?? 0;
  const partialNote = partial ? failedTaskCreditsNote(task) : null;

  return (
    <div
      className="creation-progress creation-progress--stage"
      aria-live="polite"
    >
      {poster ? (
        <div className="creation-progress-poster" aria-hidden>
          {poster}
          <span className="creation-progress-scrim" />
        </div>
      ) : null}
      <ol className="creation-progress-stages">
        {VIDEO_STAGE_LABELS.map((label, index) => (
          <li
            key={label}
            className={
              index === stageIndex
                ? "is-active"
                : index < stageIndex
                  ? "is-done"
                  : ""
            }
          >
            {label}
          </li>
        ))}
      </ol>
      <progress
        aria-label="生成进度"
        className="creation-progress-bar"
        max={100}
        value={completed ? 100 : progress}
      />
      <div className="creation-progress-meta">
        <span>{completed ? "生成完成" : `${progress}%`}</span>
        {!completed && formatElapsed(task.submitted) ? (
          <span>已等待 {formatElapsed(task.submitted)}</span>
        ) : null}
      </div>
      <p className="creation-progress-copy">
        {partial
          ? `已生成 ${task.deliverableCount} 条成片，可以查看、播放或下载；其余${
              task.status === "uncertain" ? "任务状态待确认" : "未生成成功"
            }。`
          : completed
            ? "成片已生成，可以查看、播放或下载。"
            : REASSURANCE_COPY[copyIndex]}
      </p>
      {partialNote ? (
        <p className={`creation-progress-credits is-${partialNote.tone}`}>
          {partialNote.text}
        </p>
      ) : null}
      {completed ? (
        // 拿到成片的第一时间提醒：直链可能有有效期，失效后无法找回（FIX-02）。
        <p className="creation-progress-copy" role="note">
          {DIRECT_RESULT_RETENTION_HINT}
        </p>
      ) : null}
    </div>
  );
}

function SavedPromptImporter({
  onImport,
}: {
  onImport: (
    promptText: string,
    context?: SavedPromptItem["generation_context"],
  ) => void;
}) {
  const [open, setOpen] = useState(false);
  const [prompts, setPrompts] = useState<SavedPromptItem[]>();
  const [error, setError] = useState<string>();
  const { review, notify, user } = useStudio();
  const readOnly = user.role === "auditor";

  const toggle = () => {
    if (readOnly) return;
    const next = !open;
    setOpen(next);
    if (next && prompts === undefined && !error && !review) {
      void listUserSavedPrompts()
        .then(setPrompts)
        .catch(() => setError("我的提示词暂时读取失败，请稍后重试。"));
    }
  };

  return (
    <div className="creation-prompt-import">
      <Button variant="quiet" disabled={readOnly} onClick={toggle}>
        <Icon name="arrow" size={16} /> 导入提示词
      </Button>
      {open && (
        <div
          className="creation-prompt-list"
          role="listbox"
          aria-label="我的提示词"
        >
          {review ? (
            <p>审核示例不提供提示词库。</p>
          ) : error ? (
            <p>{error}</p>
          ) : prompts === undefined ? (
            <p>正在读取我的提示词…</p>
          ) : prompts.length === 0 ? (
            <p>
              还没有保存过提示词。在项目拆解中修订反推提示词并保存后会出现在这里。
            </p>
          ) : (
            prompts.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  onImport(item.prompt_text, item.generation_context);
                  notify(`已导入「${item.name}」，可继续修改。`);
                  setOpen(false);
                }}
              >
                <strong>{item.name}</strong>
                <small>{item.prompt_text.slice(0, 60)}</small>
              </button>
            ))
          )}
        </div>
      )}
    </div>
  );
}

function ShotTableImporter({
  disabled = false,
  onImport,
}: {
  disabled?: boolean;
  onImport: (promptText: string) => void;
}) {
  const { notify } = useStudio();
  const importFromClipboard = async () => {
    if (disabled) return;
    try {
      if (!navigator.clipboard?.readText)
        throw new Error("当前环境不支持读取剪贴板");
      const result = promptTextFromShotTableClipboard(
        await navigator.clipboard.readText(),
      );
      if (!result.ok) {
        notify(result.error);
        return;
      }
      onImport(result.promptText);
      notify("分镜表已导入，请点击“AI 优化”。");
    } catch {
      notify("无法读取剪贴板，请检查剪贴板权限后重试。");
    }
  };
  return (
    <Button
      variant="quiet"
      disabled={disabled}
      onClick={() => void importFromClipboard()}
    >
      <Icon name="copy" size={16} /> 导入分镜脚本
    </Button>
  );
}

type UploadKind = "image" | "video" | "audio";

/** 与后端 ALLOWED_UPLOADS 及参考音频白名单对齐；accept 与匹配都按扩展名，
 *  因为 WebView 给出的 MIME 会漂移（.m4a→audio/x-m4a、.opus→audio/ogg 等），
 *  按 MIME 精确比对会把合法文件挡在门外。 */
const UPLOAD_EXTENSIONS: Record<UploadKind, string[]> = {
  image: [".png", ".jpg", ".jpeg"],
  video: [".mp4", ".mov"],
  audio: [".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"],
};

function uploadKindForFile(
  file: File,
  acceptKinds: UploadKind[],
): UploadKind | undefined {
  const name = file.name.toLowerCase();
  return acceptKinds.find((item) =>
    UPLOAD_EXTENSIONS[item].some((extension) => name.endsWith(extension)),
  );
}

function VideoMaterialUpload({
  disabled = false,
  dropzone = false,
  group,
  label,
  acceptKinds = ["image"],
  onUploaded,
}: {
  disabled?: boolean;
  dropzone?: boolean;
  group: string;
  label: string;
  acceptKinds?: UploadKind[];
  onUploaded: (asset: StudioAsset) => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [progress, setProgress] = useState<number>();
  const uploadingRef = useRef(false);
  const [dragOver, setDragOver] = useState(false);
  const { review, notify, user } = useStudio();
  const readOnly = user.role === "auditor";
  const onUploadedRef = useRef(onUploaded);
  const mountedRef = useRef(false);
  onUploadedRef.current = onUploaded;
  const acceptsMedia =
    acceptKinds.includes("video") || acceptKinds.includes("audio");

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const upload = async (file: File) => {
    if (readOnly || disabled || uploadingRef.current) return;
    const kind = uploadKindForFile(file, acceptKinds);
    if (!kind) {
      notify(
        acceptsMedia
          ? "仅支持 PNG、JPEG 图片，MP4、MOV 视频，或 MP3、WAV、M4A、AAC、FLAC、OGG、OPUS 音频。"
          : "仅支持 PNG 或 JPEG 图片。",
      );
      return;
    }
    if (review) {
      notify("审核示例不上传素材。");
      return;
    }
    uploadingRef.current = true;
    setProgress(0);
    try {
      let asset: StudioAsset;
      if (kind === "image") {
        asset = await uploadVideoMaterial(file, group, setProgress);
      } else {
        // 视频/音频参考上传前先探测时长，超出 2–15 秒直接拦截、不发上传请求。
        // 探测失败的报错本身可操作（换格式/裁剪），单独成支透出，不再落到
        // 下面的「上传失败，请稍后重试」通用分支。
        let duration: number;
        try {
          duration =
            kind === "video"
              ? await readVideoDuration(file)
              : await readAudioDuration(file);
        } catch (error) {
          if (mountedRef.current) {
            notify(
              error instanceof Error && error.message
                ? error.message
                : kind === "video"
                  ? "无法读取视频时长，请改用 MP4 或 MOV 文件后重试。"
                  : "无法读取音频时长，请改用 MP3、WAV、M4A 等常见格式后重试。",
            );
          }
          return;
        }
        if (duration < MIN_REFERENCE_MEDIA_SECONDS) {
          if (mountedRef.current)
            notify(
              kind === "video"
                ? `参考视频时长不能短于 ${MIN_REFERENCE_MEDIA_SECONDS} 秒，请更换素材或裁剪后上传。`
                : `参考音频时长不能短于 ${MIN_REFERENCE_MEDIA_SECONDS} 秒，请更换素材或裁剪后上传。`,
            );
          return;
        }
        if (duration > MAX_REFERENCE_MEDIA_SECONDS) {
          if (mountedRef.current)
            notify(
              kind === "video"
                ? `参考视频时长不能超过 ${MAX_REFERENCE_MEDIA_SECONDS} 秒，请裁剪后再上传。`
                : `参考音频时长不能超过 ${MAX_REFERENCE_MEDIA_SECONDS} 秒，请裁剪后再上传。`,
            );
          return;
        }
        asset =
          kind === "video"
            ? await uploadVideoMaterial(file, group, setProgress)
            : await uploadReferenceAudioMaterial(file, duration, setProgress);
      }
      if (kind === "video") {
        // REFERENCE-MATERIAL-PREVIEW：本机上传的视频就地抽一帧，列表立刻有图，
        // 不必等服务端首帧缩略图；失败只损失缩略图，不影响上传结果。
        try {
          const poster = await readVideoFirstFrame(file);
          if (poster) asset = { ...asset, poster };
        } catch {
          // 上传结果仍可直接播放；服务端批量预览会继续尝试补齐封面。
        }
      }
      if (mountedRef.current) {
        onUploadedRef.current(asset);
        notify(`${label}「${file.name}」已上传到素材库。`);
      }
    } catch {
      if (mountedRef.current) notify("素材上传失败，请稍后重试。");
    } finally {
      uploadingRef.current = false;
      if (mountedRef.current) setProgress(undefined);
    }
  };

  return (
    <>
      <button
        className={
          dropzone
            ? `creation-upload-dropzone ${dragOver ? "is-dragging" : ""}`
            : "creation-upload-mini"
        }
        aria-label={dropzone ? "上传文件" : undefined}
        onDragOver={(event) => {
          if (!dropzone) return;
          event.preventDefault();
          if (!readOnly && !disabled) setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(event) => {
          if (!dropzone) return;
          event.preventDefault();
          setDragOver(false);
          if (readOnly || disabled || uploadingRef.current) return;
          const files = event.dataTransfer.files;
          if (files.length !== 1) {
            notify("请每次添加一个文件，便于核对参考素材编号。");
            return;
          }
          void upload(files[0]);
        }}
        disabled={readOnly || disabled || progress !== undefined}
        onClick={() => inputRef.current?.click()}
        type="button"
      >
        {dropzone && <Icon name="plus" size={38} />}
        <span>
          {progress !== undefined
            ? `上传中 ${progress}%`
            : dropzone
              ? "上传文件"
              : "本机上传"}
        </span>
        {dropzone && <small>点击或拖拽添加</small>}
      </button>
      <input
        accept={acceptKinds
          .flatMap((item) => UPLOAD_EXTENSIONS[item])
          .join(",")}
        aria-label={`上传${label}`}
        disabled={readOnly || disabled}
        hidden
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) void upload(file);
          event.target.value = "";
        }}
        ref={inputRef}
        type="file"
      />
    </>
  );
}

function VideoFrameCard({
  asset,
  disabled,
  label,
  optionalLabel,
  picker,
  onChooseLibrary,
  onRemove,
  onUploaded,
}: {
  asset?: StudioAsset;
  disabled: boolean;
  label: "首帧" | "尾帧";
  optionalLabel: string;
  picker: "first-frame" | "tail-frame";
  onChooseLibrary: (picker: "first-frame" | "tail-frame") => void;
  onRemove: () => void;
  onUploaded: (asset: StudioAsset) => void;
}) {
  const [sourceOpen, setSourceOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const closeAndRestoreFocus = () => {
    setSourceOpen(false);
    requestAnimationFrame(() => triggerRef.current?.focus());
  };
  const chooseLibrary = () => {
    setSourceOpen(false);
    onChooseLibrary(picker);
  };
  return (
    <div className="creation-frame-slot">
      <button
        aria-haspopup="dialog"
        aria-label={asset ? `更换${label}` : `添加${label}`}
        className="creation-frame-card"
        disabled={disabled}
        onClick={() => setSourceOpen(true)}
        ref={triggerRef}
        type="button"
      >
        {asset ? (
          <Media asset={asset} alt={label} presentation="video" />
        ) : (
          <span className="creation-frame-empty">
            <Icon name="plus" size={38} />
            <strong>{`添加${label}`}</strong>
            <small>从素材库选择或本地上传</small>
          </span>
        )}
        <span className="creation-frame-card-label">
          {asset ? `${label} · 点击更换` : optionalLabel}
        </span>
      </button>
      {asset && (
        <Button variant="quiet" disabled={disabled} onClick={onRemove}>
          {`移除${label}`}
        </Button>
      )}
      {sourceOpen && (
        <StudioDialog title={`选择${label}来源`} onClose={closeAndRestoreFocus}>
          <p className="creation-frame-source-copy">
            从素材库选择已有图片，或从本机上传新图片。
          </p>
          <div className="creation-frame-source-actions">
            <Button variant="outline" onClick={chooseLibrary}>
              从素材库选择
            </Button>
            <VideoMaterialUpload
              disabled={disabled}
              group={`${label}素材`}
              label={label}
              onUploaded={(uploadedAsset) => {
                onUploaded(uploadedAsset);
                closeAndRestoreFocus();
              }}
            />
          </div>
        </StudioDialog>
      )}
    </div>
  );
}

/** 参考素材缩略图/预览解析（REFERENCE-MATERIAL-PREVIEW）：一次批量授权换整表
 * 地址——图片直出本体签名地址，视频额外拿服务端首帧缩略图；结果按 id 增量合并
 * 并缓存，只对尚未就绪的 id 发请求，卸载时释放持有的本机 Blob URL。
 * 依赖只跟「可解析 id 集合 / 用户 / 重试令牌」，不跟每次都新建的素材数组。 */
function useReferencePreviews(assets: StudioAsset[], userId: string) {
  const [entries, setEntries] = useState<ReferencePreviewMap>({});
  const entriesRef = useRef(entries);
  entriesRef.current = entries;
  const assetsRef = useRef(assets);
  assetsRef.current = assets;
  const [retryToken, setRetryToken] = useState(0);
  const operationRef = useRef(0);
  const targetKey = referencePreviewTargets(assets).join("|");

  useEffect(() => {
    // retryToken 只作为「同一批 id 重新解析」的触发器参与依赖。
    void retryToken;
    const ids = targetKey ? targetKey.split("|") : [];
    if (!ids.length) {
      releaseReferencePreviews(entriesRef.current);
      setEntries({});
      return;
    }
    const operation = ++operationRef.current;
    const pending = ids.filter(
      (id) => entriesRef.current[id]?.status !== "ready",
    );
    if (!pending.length) return;
    setEntries((previous) => markReferencePreviewsLoading(previous, pending));
    // 放进 then 里调用：解析器在缺少缓存上下文等场景可能同步抛错，这里统一收敛
    // 成「可见的失败 + 可重试」，绝不让参考列表把整页渲染带崩。
    void Promise.resolve()
      .then(() =>
        getMaterialBatchPreviews(
          userId,
          pending.map((id) => ({ id, populate: false })),
          {},
        ),
      )
      .then((batch) => {
        if (operation !== operationRef.current) return;
        setEntries((previous) => {
          const resolved = referencePreviewEntries(
            assetsRef.current,
            pending,
            batch,
          );
          // 被替换的旧结果可能持有 Blob URL，先释放再合并。
          for (const id of pending) {
            if (resolved[id]) previous[id]?.release?.();
          }
          return mergeReferencePreviews(previous, resolved);
        });
      })
      .catch((cause: unknown) => {
        if (operation !== operationRef.current) return;
        const message = customerVisibleErrorMessage(
          cause,
          "缩略图暂不可用，请重试。",
        );
        setEntries((previous) => {
          const failed: ReferencePreviewMap = {};
          for (const id of pending) failed[id] = { status: "error", message };
          return mergeReferencePreviews(previous, failed);
        });
      });
    return () => {
      operationRef.current += 1;
    };
  }, [targetKey, userId, retryToken]);

  useEffect(() => () => releaseReferencePreviews(entriesRef.current), []);

  const retry = useCallback((assetId: string) => {
    setEntries((previous) => clearReferencePreview(previous, assetId));
    setRetryToken((token) => token + 1);
  }, []);

  return { entries, retry };
}

const PROMPT_MODE_LABELS: Record<H3Mode, string> = {
  T2VA: "文生视频",
  I2VA: "首帧生视频",
  FL2VA: "首尾帧生视频",
  L2VA: "尾帧生视频",
  Ref2VA: "参考生视频",
};

function promptModeLabel(mode: H3Mode | undefined): string {
  return mode ? `${PROMPT_MODE_LABELS[mode]}（${mode}）` : "未记录";
}

/** 用途是自由文本，但快捷项按顿号/逗号拼装，两者共用同一套切分口径。 */
function purposeTerms(value?: string): string[] {
  return (value ?? "")
    .split(/[、,，]/)
    .map((term) => term.trim())
    .filter(Boolean);
}

function selectPurposeTerm(
  kind: AssetKind,
  selected: string[],
  term: string,
): string {
  // 音频用途是单选：「音色参考」与「不用它的声音」互斥，多选会让提示词自相矛盾。
  if (kind === "audio")
    return selected.includes(term) && selected.length === 1 ? "" : term;
  return (
    selected.includes(term)
      ? selected.filter((item) => item !== term)
      : [...selected, term]
  ).join("、");
}

export function VideoPage() {
  const {
    state,
    data,
    patchDraft,
    navigate,
    openPicker,
    saveDraft,
    requestGeneration,
    updateData,
    notify,
    review,
    videoCapabilities,
    videoCapabilitiesStatus,
    retryVideoCapabilities,
    referenceAssetsPending,
    referenceAssetsError,
    retryReferenceAssets,
    user,
  } = useStudio();
  const readOnly = user.role === "auditor";
  const [previewReferenceId, setPreviewReferenceId] = useState<string>();
  const [referencePreviewDialogId, setReferencePreviewDialogId] =
    useState<string>();
  const [resolvedReferencePreview, setResolvedReferencePreview] =
    useState<StudioAsset>();
  const [referencePreviewLoading, setReferencePreviewLoading] = useState(false);
  const [referencePreviewError, setReferencePreviewError] = useState("");
  const [shotTableImported, setShotTableImported] = useState(false);
  const referencePreviewRequestRef = useRef(0);
  const referencePreviewTriggerRef = useRef<HTMLButtonElement | null>(null);
  const closeReferencePreview = () => {
    setReferencePreviewDialogId(undefined);
    requestAnimationFrame(() =>
      referencePreviewTriggerRef.current?.focus({ preventScroll: true }),
    );
  };
  const referenceMode = state.page === "reference";
  const currentPromptMode: H3Mode = referenceMode
    ? "Ref2VA"
    : state.draft.firstFrameId && state.draft.tailFrameId
      ? "FL2VA"
      : state.draft.firstFrameId
        ? "I2VA"
        : state.draft.tailFrameId
          ? "L2VA"
          : "T2VA";
  const importedPromptMode = state.draft.importedPromptContext?.mode;
  const importedModeMismatch = Boolean(
    importedPromptMode && importedPromptMode !== currentPromptMode,
  );
  const storedFirstFrame =
    findAsset(data.assets, state.draft.firstFrameId) ??
    findAsset(data.materials, state.draft.firstFrameId);
  const [resolvedFirstFrame, setResolvedFirstFrame] = useState<StudioAsset>();
  const [firstFrameLoading, setFirstFrameLoading] = useState(false);
  const [firstFrameError, setFirstFrameError] = useState("");
  const [firstFrameLoadAttempt, setFirstFrameLoadAttempt] = useState(0);
  const firstFrameRequestRef = useRef(0);
  const firstFramePromiseRef = useRef<
    | {
        key: string;
        promise: ReturnType<typeof getAssetDownloadUrl>;
      }
    | undefined
  >(undefined);
  const firstFrameId = state.draft.firstFrameId;
  const usableStoredFirstFrame =
    storedFirstFrame?.kind === "image" && storedFirstFrame.url
      ? storedFirstFrame
      : undefined;
  const firstFrame =
    usableStoredFirstFrame ??
    (resolvedFirstFrame?.id === firstFrameId ? resolvedFirstFrame : undefined);

  useEffect(() => {
    const requestId = ++firstFrameRequestRef.current;
    if (referenceMode || review || !firstFrameId || usableStoredFirstFrame) {
      setResolvedFirstFrame(undefined);
      setFirstFrameLoading(false);
      setFirstFrameError("");
      return;
    }

    setResolvedFirstFrame(undefined);
    setFirstFrameLoading(true);
    setFirstFrameError("");
    const key = `${firstFrameId}:${firstFrameLoadAttempt}`;
    const existing = firstFramePromiseRef.current;
    const promise =
      existing?.key === key
        ? existing.promise
        : getAssetDownloadUrl(firstFrameId);
    firstFramePromiseRef.current = { key, promise };

    void promise
      .then(({ url }) => {
        if (firstFrameRequestRef.current !== requestId) return;
        const asset: StudioAsset = {
          ...storedFirstFrame,
          id: firstFrameId,
          assetId: storedFirstFrame?.assetId ?? firstFrameId,
          name: storedFirstFrame?.name ?? "已确认置换首帧",
          kind: "image",
          url,
          group: storedFirstFrame?.group ?? "置换首帧",
          source: storedFirstFrame?.source ?? "人物置换",
          saved: true,
          delivery: storedFirstFrame?.delivery ?? "stored",
        };
        setResolvedFirstFrame(asset);
        setFirstFrameLoading(false);
        updateData((previous) => ({
          ...previous,
          assets: [
            asset,
            ...previous.assets.filter((item) => item.id !== asset.id),
          ],
        }));
      })
      .catch((cause: unknown) => {
        if (firstFrameRequestRef.current !== requestId) return;
        setFirstFrameLoading(false);
        setFirstFrameError(
          customerVisibleErrorMessage(cause, "首帧预览读取失败，请重试。"),
        );
      });

    return () => {
      if (firstFrameRequestRef.current === requestId)
        firstFrameRequestRef.current += 1;
    };
  }, [
    firstFrameId,
    firstFrameLoadAttempt,
    referenceMode,
    review,
    storedFirstFrame,
    updateData,
    usableStoredFirstFrame,
  ]);
  const tailFrame =
    findAsset(data.assets, state.draft.tailFrameId) ??
    findAsset(data.materials, state.draft.tailFrameId);
  const referenceValidation = validateReferences(
    state.draft.referenceIds,
    [...data.assets, ...data.materials],
    {
      maxReferenceImages:
        videoCapabilities?.max_reference_images ?? DEFAULT_MAX_REFERENCE_IMAGES,
      maxReferenceVideos:
        videoCapabilities?.max_reference_videos ?? DEFAULT_MAX_REFERENCE_VIDEOS,
      maxReferenceAudios:
        videoCapabilities?.max_reference_audios ?? DEFAULT_MAX_REFERENCE_AUDIOS,
    },
  );
  const references = referenceValidation.assets;
  const referencePreviews = useReferencePreviews(references, user.id);
  const selectedReferenceAsset =
    references.find((asset) => asset.id === previewReferenceId) ??
    references[0];
  const selectedReferenceEntry = selectedReferenceAsset
    ? referencePreviews.entries[referencePreviewAssetId(selectedReferenceAsset)]
    : undefined;
  const selectedReferencePreviewAsset = selectedReferenceAsset
    ? {
        ...selectedReferenceAsset,
        url: selectedReferenceEntry?.mediaUrl ?? selectedReferenceAsset.url,
        poster: selectedReferenceEntry?.poster ?? selectedReferenceAsset.poster,
      }
    : undefined;
  const referencePreviewDialogAsset = references.find(
    (asset) => asset.id === referencePreviewDialogId,
  );
  const referencePreviewEntry = referencePreviewDialogAsset
    ? referencePreviews.entries[
        referencePreviewAssetId(referencePreviewDialogAsset)
      ]
    : undefined;
  const referencePreviewMedia = !referencePreviewDialogAsset
    ? undefined
    : resolvedReferencePreview &&
        resolvedReferencePreview.id === referencePreviewDialogId
      ? {
          ...resolvedReferencePreview,
          poster:
            referencePreviewEntry?.poster ?? resolvedReferencePreview.poster,
        }
      : referencePreviewDialogAsset.url
        ? {
            ...referencePreviewDialogAsset,
            poster:
              referencePreviewEntry?.poster ??
              referencePreviewDialogAsset.poster,
          }
        : referencePreviewEntry?.mediaUrl
          ? {
              ...referencePreviewDialogAsset,
              url: referencePreviewEntry.mediaUrl,
              poster:
                referencePreviewEntry.poster ??
                referencePreviewDialogAsset.poster,
            }
          : undefined;
  useEffect(() => {
    const requestId = ++referencePreviewRequestRef.current;
    if (!referencePreviewDialogAsset) {
      setResolvedReferencePreview(undefined);
      setReferencePreviewLoading(false);
      setReferencePreviewError("");
      return;
    }
    if (referencePreviewDialogAsset.url) {
      setResolvedReferencePreview(referencePreviewDialogAsset);
      setReferencePreviewLoading(false);
      setReferencePreviewError("");
      return;
    }
    // 列表已经批量解析过的地址直接复用，弹窗不再重复授权一次。
    const resolvedFromList =
      referencePreviews.entries[
        referencePreviewAssetId(referencePreviewDialogAsset)
      ];
    if (resolvedFromList?.status === "ready" && resolvedFromList.mediaUrl) {
      setResolvedReferencePreview({
        ...referencePreviewDialogAsset,
        url: resolvedFromList.mediaUrl,
      });
      setReferencePreviewLoading(false);
      setReferencePreviewError("");
      return;
    }

    setResolvedReferencePreview(undefined);
    setReferencePreviewLoading(true);
    setReferencePreviewError("");
    void getAssetDownloadUrl(
      referencePreviewDialogAsset.assetId ?? referencePreviewDialogAsset.id,
    )
      .then(({ url }) => {
        if (referencePreviewRequestRef.current !== requestId) return;
        setResolvedReferencePreview({ ...referencePreviewDialogAsset, url });
        setReferencePreviewLoading(false);
      })
      .catch((cause: unknown) => {
        if (referencePreviewRequestRef.current !== requestId) return;
        setReferencePreviewLoading(false);
        setReferencePreviewError(
          customerVisibleErrorMessage(cause, "素材预览读取失败，请重试。"),
        );
      });

    return () => {
      if (referencePreviewRequestRef.current === requestId)
        referencePreviewRequestRef.current += 1;
    };
  }, [referencePreviewDialogAsset, referencePreviews.entries]);
  const effectiveCapabilitiesStatus = review
    ? "ready"
    : (videoCapabilitiesStatus ?? (videoCapabilities ? "ready" : "loading"));
  const videoCapabilityPending =
    !referenceMode && effectiveCapabilitiesStatus === "loading";
  const videoCapabilityError =
    !referenceMode && effectiveCapabilitiesStatus === "error";
  const videoModeDisabled =
    !referenceMode &&
    !review &&
    (firstFrameId
      ? videoCapabilities?.i2v_enabled === false
      : videoCapabilities?.t2v_enabled === false);
  const referenceCapabilityPending =
    referenceMode && effectiveCapabilitiesStatus === "loading";
  const referenceCapabilityError =
    referenceMode && effectiveCapabilitiesStatus === "error";
  const referenceModeDisabled =
    referenceMode && !review && videoCapabilities?.r2v_enabled === false;
  const referenceHasIssues =
    !referenceAssetsPending &&
    !referenceAssetsError &&
    referenceValidation.issues.length > 0;
  const referenceAtLimit =
    !referenceHasIssues &&
    referenceValidation.imageCount >= referenceValidation.imageLimit &&
    referenceValidation.videoCount >= referenceValidation.videoLimit &&
    referenceValidation.audioCount >= referenceValidation.audioLimit;
  // 合并上传区（上传框 + 从素材库选择）共用同一套禁用条件。
  const referenceAddingDisabled =
    readOnly ||
    referenceCapabilityPending ||
    referenceCapabilityError ||
    referenceModeDisabled ||
    referenceHasIssues ||
    referenceAssetsPending ||
    referenceAssetsError ||
    referenceAtLimit;
  // 参考生视频（六段式）与文/图生视频（集成描述）是两套提示词实现：正文分仓，
  // 切页签不会互相覆盖，提交时按当前模式取对应那份。
  const videoPrompt = referenceMode
    ? (state.draft.referencePrompt ?? "")
    : state.draft.prompt;
  const ready =
    Boolean(videoPrompt.trim()) &&
    !state.draft.replicaPreparationPending &&
    (referenceMode
      ? references.length > 0 &&
        !referenceCapabilityPending &&
        !referenceCapabilityError &&
        !referenceModeDisabled &&
        !referenceHasIssues &&
        !referenceAssetsPending &&
        !referenceAssetsError
      : !videoCapabilityPending &&
        !videoCapabilityError &&
        !videoModeDisabled &&
        (!firstFrameId || Boolean(firstFrame)));
  // T2V 提交前的「建议优化提示词」引导（非强制）：仅当当前为文生视频、
  // 已填写提示词、且本会话尚未对当前文本应用过 AI 优化时提示。用户可
  // 忽略直接提交；readAppliedOptimization 命中已优化收据时返回 source="ai"。
  const promptOptimizationScope = `${user.id}:${state.page}`;
  const promptAlreadyOptimized =
    readAppliedOptimization(promptOptimizationScope, videoPrompt).source ===
    "ai";
  const suggestOptimizePrompt =
    !referenceMode &&
    currentPromptMode === "T2VA" &&
    !readOnly &&
    Boolean(videoPrompt.trim()) &&
    !promptAlreadyOptimized;
  // 参考生视频的两个状态位：已是六段式 → 按钮只做优化；否则按钮负责从需求生成。
  // 生成中禁用「生成视频」——半成品提示词提交会被服务端结构门禁拒绝，不如在入口拦住。
  const referenceStructured = referenceMode && hasRef2vaStructure(videoPrompt);
  const [promptBusy, setPromptBusy] = useState(false);
  const [regenerateSignal, setRegenerateSignal] = useState(0);
  const videoTask = state.draft.videoBatchId
    ? data.tasks.find((task) => task.id === state.draft.videoBatchId)
    : undefined;
  const patchVideoPrompt = (text: string, extra: Partial<StudioDraft> = {}) =>
    patchDraft(
      referenceMode
        ? { referencePrompt: text, ...extra }
        : { prompt: text, ...extra },
    );

  const appendMaterial = (asset: StudioAsset) => {
    updateData((previous) => ({
      ...previous,
      materials: [
        asset,
        ...previous.materials.filter((item) => item.id !== asset.id),
      ],
    }));
  };

  const addReference = (asset: StudioAsset) => {
    appendMaterial(asset);
    if (referenceHasIssues) {
      notify("请先整理旧草稿中的无效参考素材。");
      return;
    }
    if (state.draft.referenceIds.includes(asset.id)) {
      notify("该参考素材已选择，请勿重复添加。");
      return;
    }
    const atKindLimit =
      asset.kind === "image"
        ? referenceValidation.imageCount >= referenceValidation.imageLimit
        : asset.kind === "video"
          ? referenceValidation.videoCount >= referenceValidation.videoLimit
          : referenceValidation.audioCount >= referenceValidation.audioLimit;
    if (atKindLimit) {
      notify(
        asset.kind === "image"
          ? `当前最多选择 ${referenceValidation.imageLimit} 张参考图。`
          : asset.kind === "video"
            ? `当前最多选择 ${referenceValidation.videoLimit} 个参考视频。`
            : `当前最多选择 ${referenceValidation.audioLimit} 个参考音频。`,
      );
      return;
    }
    patchDraft({
      referenceIds: [...state.draft.referenceIds, asset.id],
    });
  };

  const generationActions = (
    <div className="creation-form-actions">
      {suggestOptimizePrompt && (
        <p className="creation-optimize-hint" role="status">
          <Icon name="sparkles" size={14} />
          <span>
            建议先点击“AI 优化提示词”，把描述整理成符合 H3 标准格式（镜头 / 声景
            / 配乐）再生成，成片更稳定；也可直接提交。
          </span>
        </p>
      )}
      <Button
        variant="outline"
        disabled={readOnly}
        onClick={() => !readOnly && saveDraft()}
      >
        保存草稿
      </Button>
      <Button
        variant="primary"
        disabled={readOnly || !ready || promptBusy}
        onClick={() => requestGeneration("视频生成")}
      >
        <Icon name="play" />
        生成视频
      </Button>
    </div>
  );

  return (
    <section
      className="creation-page creation-video-workspace creation-video-workspace--split"
      aria-label="AI 视频"
    >
      <CreationNavigation />
      <div className="creation-reference-toolbar">
        <Tabs
          items={[
            { id: "video", label: "文/图生视频" },
            { id: "reference", label: "参考生视频" },
          ]}
          value={referenceMode ? "reference" : "video"}
          onChange={(value) =>
            navigate(value === "reference" ? "reference" : "video")
          }
        />
        {referenceMode ? <PromptTutorialButton /> : null}
      </div>
      <div
        className={`creation-video-grid ${referenceMode ? "reference" : ""}`}
      >
        <Panel className="creation-video-form">
          {referenceMode ? (
            <ControlGroup
              label={
                <>
                  <b className="creation-step-number">01</b> 参考素材
                </>
              }
            >
              {referenceCapabilityPending && (
                <p className="settings-error" role="status">
                  正在读取参考生视频能力，请稍候。
                </p>
              )}
              {referenceCapabilityError && (
                <div>
                  <p className="settings-error" role="alert">
                    视频生成能力读取失败，请重试。
                  </p>
                  <Button onClick={retryVideoCapabilities} variant="outline">
                    重试读取视频能力
                  </Button>
                </div>
              )}
              {referenceAssetsPending && (
                <p className="settings-error" role="status">
                  正在恢复草稿参考图，请稍候。
                </p>
              )}
              {referenceAssetsError && (
                <div>
                  <p className="settings-error" role="alert">
                    草稿参考图读取失败，请重试。
                  </p>
                  <Button onClick={retryReferenceAssets} variant="outline">
                    重试读取草稿参考图
                  </Button>
                </div>
              )}
              {referenceModeDisabled && (
                <div>
                  <p className="settings-error" role="alert">
                    参考生视频当前未开放，请等待能力开启后再提交。
                  </p>
                  <Button onClick={retryVideoCapabilities} variant="outline">
                    刷新开放状态
                  </Button>
                </div>
              )}
              {!referenceAssetsPending &&
                !referenceAssetsError &&
                referenceValidation.issues.map((issue) => (
                  <p className="settings-error" key={issue} role="alert">
                    {issue}
                  </p>
                ))}
              {referenceHasIssues && (
                <Button
                  disabled={readOnly}
                  onClick={() =>
                    !readOnly &&
                    patchDraft({ referenceIds: referenceValidation.repairIds })
                  }
                  variant="outline"
                >
                  整理参考素材
                </Button>
              )}
              <div className="creation-reference-upload">
                <VideoMaterialUpload
                  key={`reference-upload-${state.draft.id}`}
                  disabled={referenceAddingDisabled}
                  acceptKinds={["image", "video", "audio"]}
                  dropzone
                  group="参考素材"
                  label="参考素材"
                  onUploaded={addReference}
                />
                <small className="creation-reference-counter">
                  {[
                    `参考图 ${referenceValidation.imageCount}/${referenceValidation.imageLimit}`,
                    `视频 ${referenceValidation.videoCount}/${referenceValidation.videoLimit}`,
                    `音频 ${referenceValidation.audioCount}/${referenceValidation.audioLimit}`,
                  ].join(" · ")}
                </small>
                <Button
                  disabled={referenceAddingDisabled}
                  onClick={() => openPicker("reference")}
                  variant="outline"
                >
                  <Icon name="upload" />
                  <span>从素材库选择</span>
                </Button>
              </div>
              <div className="creation-reference-materials">
                {references.length ? (
                  <div className="creation-reference-list">
                    {references.map((asset, index) => {
                      const entry =
                        referencePreviews.entries[
                          referencePreviewAssetId(asset)
                        ];
                      const view = referencePreviewView(asset, entry);
                      return (
                        <div className="creation-reference-row" key={asset.id}>
                          <button
                            type="button"
                            className="creation-reference-preview-button"
                            aria-label={`预览 ${asset.name}`}
                            aria-pressed={previewReferenceId === asset.id}
                            onClick={(event) => {
                              referencePreviewTriggerRef.current =
                                event.currentTarget;
                              setPreviewReferenceId(asset.id);
                              setReferencePreviewDialogId(asset.id);
                            }}
                          >
                            <Media
                              asset={view.asset}
                              alt={
                                asset.kind === "audio" ? "音频预览" : asset.name
                              }
                              fallback={
                                view.placeholder ? (
                                  <span className="creation-reference-placeholder">
                                    <span className="creation-reference-name">
                                      {asset.kind === "audio"
                                        ? "音频预览"
                                        : asset.name}
                                    </span>
                                    <small>{view.placeholder}</small>
                                  </span>
                                ) : undefined
                              }
                            />
                          </button>
                          <span className="creation-reference-copy">
                            <strong>
                              @{index + 1} → &lt;
                              {asset.kind === "image"
                                ? "Picture"
                                : asset.kind === "video"
                                  ? "Video"
                                  : "Audio"}{" "}
                              {
                                references
                                  .slice(0, index + 1)
                                  .filter((item) => item.kind === asset.kind)
                                  .length
                              }
                              &gt; {asset.name}
                            </strong>
                            <small>
                              {assetKindNames[asset.kind]} · {asset.source}
                            </small>
                            {entry?.status === "error" ? (
                              <button
                                className="creation-reference-retry"
                                type="button"
                                aria-label={`重试 ${asset.name} 的缩略图`}
                                onClick={() =>
                                  referencePreviews.retry(
                                    referencePreviewAssetId(asset),
                                  )
                                }
                              >
                                重试缩略图
                              </button>
                            ) : null}
                          </span>
                          <span className="creation-purpose-field">
                            <input
                              aria-label={`${asset.name}的参考用途`}
                              placeholder={
                                asset.kind === "audio"
                                  ? "参考用途，如音色参考、节奏参考（可留空）"
                                  : "参考用途，如人物、服装、场景"
                              }
                              disabled={readOnly}
                              value={
                                state.draft.referencePurposes?.[asset.id] ?? ""
                              }
                              maxLength={200}
                              onChange={(event) =>
                                patchDraft({
                                  referencePurposes: {
                                    ...state.draft.referencePurposes,
                                    [asset.id]: event.target.value,
                                  },
                                })
                              }
                            />
                            {/* 留空不是错误：服务端会按默认用途生成并在核对区提示待确认。
                                角标只说明「这一项还没定」，避免用户以为必须填完才能生成。 */}
                            {asset.kind === "audio" &&
                            !(
                              state.draft.referencePurposes?.[asset.id] ?? ""
                            ).trim() ? (
                              <span className="creation-purpose-badge">
                                用途待确认
                              </span>
                            ) : null}
                          </span>
                          <div className="creation-purpose-chips">
                            {(
                              {
                                image: ["人物", "服装", "场景", "风格", "构图"],
                                video: ["运镜", "动作", "节奏", "构图"],
                                audio: [
                                  "音色参考",
                                  "节奏参考",
                                  "环境音参考",
                                  "不用它的声音",
                                ],
                              } as const
                            )[asset.kind].map((term) => {
                              const selected = purposeTerms(
                                state.draft.referencePurposes?.[asset.id],
                              );
                              return (
                                <button
                                  type="button"
                                  key={term}
                                  className={
                                    selected.includes(term)
                                      ? "is-on"
                                      : undefined
                                  }
                                  disabled={readOnly}
                                  onClick={() =>
                                    patchDraft({
                                      referencePurposes: {
                                        ...state.draft.referencePurposes,
                                        [asset.id]: selectPurposeTerm(
                                          asset.kind,
                                          selected,
                                          term,
                                        ),
                                      },
                                    })
                                  }
                                >
                                  {term}
                                </button>
                              );
                            })}
                            {asset.kind === "audio" ? (
                              <small className="creation-purpose-note">
                                系统不会分析音轨内容，用途只按你的说明生效；留空时按「音色参考」生成并在核对区提示待确认。
                              </small>
                            ) : null}
                          </div>
                          <Button
                            aria-label={`移除 ${asset.name}`}
                            className="creation-reference-remove"
                            disabled={readOnly}
                            onClick={() =>
                              patchDraft({
                                referenceIds: state.draft.referenceIds.filter(
                                  (id) => id !== asset.id,
                                ),
                              })
                            }
                            variant="quiet"
                          >
                            <Icon name="close" size={18} />
                          </Button>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <p className="creation-reference-empty">
                    还没有参考素材。上传本机文件或从素材库选择，第一项即 @1。
                  </p>
                )}
              </div>
              {referenceAtLimit ? (
                <p className="creation-reference-limit">
                  已达参考素材上限，需移除后才能继续添加。
                </p>
              ) : null}
              {referencePreviewDialogAsset ? (
                <StudioDialog
                  title={`预览 ${referencePreviewDialogAsset.name}`}
                  onClose={closeReferencePreview}
                >
                  {referencePreviewLoading ? (
                    <p role="status">正在读取素材预览…</p>
                  ) : referencePreviewError ? (
                    <p className="settings-error" role="alert">
                      {referencePreviewError}
                    </p>
                  ) : (
                    <Media
                      asset={referencePreviewMedia}
                      alt={referencePreviewDialogAsset.name}
                      className="creation-reference-dialog-media"
                      presentation="video"
                    />
                  )}
                </StudioDialog>
              ) : null}
            </ControlGroup>
          ) : (
            <ControlGroup
              label={
                <span className="creation-frame-heading">
                  <b className="creation-step-number">01</b> 首尾帧
                  <small>无首帧时文生视频；添加首帧后图生视频。</small>
                </span>
              }
            >
              {videoCapabilityPending && (
                <p role="status">正在读取视频生成能力，请稍候。</p>
              )}
              {videoCapabilityError && (
                <div>
                  <p className="settings-error" role="alert">
                    视频生成能力读取失败，请重试。
                  </p>
                  <Button onClick={retryVideoCapabilities} variant="outline">
                    重试读取视频能力
                  </Button>
                </div>
              )}
              {videoModeDisabled && !videoCapabilityError && (
                <div>
                  <p className="settings-error" role="alert">
                    {firstFrameId
                      ? "图生视频当前未开放，请等待能力开启后再提交。"
                      : "文生视频当前未开放，可添加首帧使用图生视频。"}
                  </p>
                  <Button onClick={retryVideoCapabilities} variant="outline">
                    刷新开放状态
                  </Button>
                </div>
              )}
              <div className="creation-frame-row">
                <VideoFrameCard
                  asset={firstFrame}
                  disabled={readOnly}
                  label="首帧"
                  optionalLabel="首帧（选填）"
                  picker="first-frame"
                  onChooseLibrary={openPicker}
                  onRemove={() => patchDraft({ firstFrameId: undefined })}
                  onUploaded={(asset) => {
                    appendMaterial(asset);
                    patchDraft({ firstFrameId: asset.id });
                  }}
                />
                <Icon name="arrow" />
                <VideoFrameCard
                  asset={tailFrame}
                  disabled={readOnly}
                  label="尾帧"
                  optionalLabel="尾帧（可选）"
                  picker="tail-frame"
                  onChooseLibrary={openPicker}
                  onRemove={() => patchDraft({ tailFrameId: undefined })}
                  onUploaded={(asset) => {
                    appendMaterial(asset);
                    patchDraft({ tailFrameId: asset.id });
                  }}
                />
              </div>
            </ControlGroup>
          )}
        </Panel>
        <Panel className="creation-video-composer">
          {state.draft.replicaPreparationPending && (
            <div role="status" className="creation-inline-error">
              <span>复刻准备尚未完成，请先交接新提示词与采用首帧。</span>
              <Button variant="outline" onClick={() => navigate("replica")}>
                返回复刻准备
              </Button>
            </div>
          )}
          <PromptEditor
            label="提示词"
            rows={24}
            showToolbarLabel
            toolbarLabel={
              <>
                <b className="creation-step-number">02</b> 画面描述
              </>
            }
            toolbarStart={
              <>
                <SavedPromptImporter
                  onImport={(promptText, context) => {
                    setShotTableImported(false);
                    patchVideoPrompt(promptText, {
                      importedPromptContext: context,
                      promptBindingsStale:
                        /<(Picture|Video|Audio)\s+\d+>|@\d+/.test(promptText),
                    });
                  }}
                />
                {!referenceMode ? (
                  <ShotTableImporter
                    disabled={readOnly}
                    onImport={(promptText) => {
                      setShotTableImported(true);
                      patchVideoPrompt(promptText, {
                        promptEdited: true,
                        importedPromptContext: undefined,
                        promptBindingsStale: false,
                      });
                    }}
                  />
                ) : null}
              </>
            }
            value={videoPrompt}
            readOnly={readOnly}
            optimizationDisabled={review}
            optimizationActionLabel={
              importedModeMismatch
                ? "按当前素材 AI 转换"
                : referenceMode
                  ? referenceStructured
                    ? "AI 优化"
                    : "生成标准提示词"
                  : shotTableImported
                    ? "AI 优化"
                    : undefined
            }
            assetNames={Object.fromEntries(
              references.map((asset) => [
                asset.assetId ?? asset.id,
                asset.name,
              ]),
            )}
            onPurposeChange={(assetId, purpose) => {
              const asset = references.find(
                (item) => (item.assetId ?? item.id) === assetId,
              );
              if (asset)
                patchDraft({
                  referencePurposes: {
                    ...state.draft.referencePurposes,
                    [asset.id]: purpose,
                  },
                });
            }}
            onOptimizationBusyChange={setPromptBusy}
            runSignal={regenerateSignal}
            scope={`${user.id}:${state.page}`}
            onChange={(text) => {
              if (
                /^(?:integrated_multimodal_description|subject_definitions)\s*:/m.test(
                  text,
                )
              )
                setShotTableImported(false);
              patchVideoPrompt(text, {
                promptEdited: true,
                importedPromptContext: undefined,
              });
            }}
            placeholder="描述镜头、场景、运动与光线"
            context={{
              route: referenceMode ? "reference" : "text_image",
              duration_seconds: state.draft.duration,
              ratio: state.draft.ratio as GenerationRatio,
              resolution: state.draft.resolution as "768P" | "2K",
              first_frame_asset_id: referenceMode
                ? undefined
                : state.draft.firstFrameId,
              last_frame_asset_id: referenceMode
                ? undefined
                : state.draft.tailFrameId,
              references: referenceMode
                ? references.map((asset) => ({
                    asset_id: asset.assetId ?? asset.id,
                    purpose:
                      state.draft.referencePurposes?.[asset.id] ||
                      "unspecified",
                  }))
                : [],
            }}
          />
          {state.draft.promptBindingsStale && (
            <div role="alert" className="h3-prompt-stale">
              {importedModeMismatch
                ? "导入模板与当前生成模式不同，请点击上方“按当前素材 AI 转换”；转换完成后会自动更新素材引用。"
                : "参考素材已变化，请核对提示词的素材编号。"}
              {/* 素材一变，提示词里的编号就可能是旧的。与其让用户自己找按钮，
                  直接把生成入口放到告警条上；生成结果仍可撤销。 */}
              {referenceMode && !importedModeMismatch ? (
                <Button
                  variant="outline"
                  disabled={readOnly || promptBusy || !videoPrompt.trim()}
                  onClick={() => setRegenerateSignal((value) => value + 1)}
                >
                  <Icon name="sparkles" size={16} />
                  重新生成标准提示词
                </Button>
              ) : null}
              <Button
                variant="quiet"
                onClick={() => patchDraft({ promptBindingsStale: false })}
                disabled={readOnly}
              >
                我已手动核对
              </Button>
            </div>
          )}
          {state.draft.importedPromptContext && (
            <div className="creation-prompt-import-context" role="status">
              <strong>
                导入模板：{promptModeLabel(importedPromptMode)}；当前模式：
                {promptModeLabel(currentPromptMode)}。
              </strong>
              <span>
                {importedModeMismatch
                  ? "模板素材类型与当前选择不同，需要重新绑定。可使用上方 AI 转换，或手动修改后核对。"
                  : "请核对模板中的素材编号是否与当前列表顺序一致。"}
              </span>
            </div>
          )}
        </Panel>

        <Panel className="creation-video-controls">
          <div className="creation-panel-title">
            <span className="creation-step-number">03</span> 生成参数
          </div>
          <ParameterControls />
        </Panel>
        <Panel className="creation-video-preview">
          <div className="creation-panel-title">
            {referenceMode ? "参考预览" : "首帧预览"}
            <small className="creation-preview-ratio">
              {(referenceMode ? references.length > 0 : Boolean(firstFrame))
                ? "原图比例"
                : "9:16"}
            </small>
          </div>
          {!referenceMode && firstFrameLoading ? (
            <Empty
              title="正在加载首帧预览"
              description="正在读取已确认置换首帧的签名地址。"
            />
          ) : !referenceMode && firstFrameError ? (
            <Empty
              title="首帧预览加载失败"
              description={firstFrameError}
              action={
                <Button
                  variant="outline"
                  onClick={() =>
                    setFirstFrameLoadAttempt((attempt) => attempt + 1)
                  }
                >
                  重试加载首帧
                </Button>
              }
            />
          ) : videoTask ? (
            taskHasDeliverable(videoTask) ? (
              <>
                {/* 已出片可播放，剩余任务的状态与计费说明仍需保留。 */}
                <StudioResultPreview
                  batchId={
                    videoTask.backendId ?? videoTask.batchId ?? videoTask.id
                  }
                  onOpenTasks={() => navigate("tasks")}
                  poster={
                    firstFrame ? (
                      <Media
                        alt="首帧预览"
                        asset={firstFrame}
                        className="creation-preview-poster-media"
                      />
                    ) : undefined
                  }
                />
                {videoTask.status !== "completed" ? (
                  <VideoProgressView task={videoTask} />
                ) : null}
              </>
            ) : (
              <VideoProgressView
                poster={
                  firstFrame ? (
                    <Media
                      alt="首帧预览"
                      asset={firstFrame}
                      className="creation-preview-poster-media"
                    />
                  ) : undefined
                }
                task={videoTask}
              />
            )
          ) : referenceMode ? (
            references.length ? (
              <Media
                asset={selectedReferencePreviewAsset}
                alt="参考画布"
                className="creation-preview-media"
                presentation="video"
              />
            ) : (
              <div className="creation-reference-preview-empty">
                <Icon name="image" size={40} />
                <p>还没有参考素材</p>
                <small>上传本机文件或从素材库选择后，这里会实时预览画面</small>
              </div>
            )
          ) : firstFrame ? (
            <Media
              asset={firstFrame}
              alt="首帧预览"
              className="creation-preview-media"
              presentation="video"
            />
          ) : (
            <Media
              alt="当前为文生视频"
              className="creation-preview-media"
              fallback={
                <Empty
                  title="当前为文生视频"
                  description="添加首帧后会在这里显示图生预览。"
                />
              }
            />
          )}
          {videoTask && !taskHasDeliverable(videoTask) ? (
            // 生成期只留一条去任务中心的出口：成片面板已经自带操作条，
            // 三道重复提示会把「正在生成」这件事淹没。
            <div className="creation-preview-footer">
              <Hint>成片与历史进度可在任务中心查看，任务记录不会丢失。</Hint>
              <Button variant="quiet" onClick={() => navigate("tasks")}>
                前往任务中心 <Icon name="arrow" />
              </Button>
            </div>
          ) : null}
        </Panel>
      </div>
      <div className="creation-video-bottom-bar">
        <div>
          <strong>
            {referenceMode
              ? "参考生视频"
              : firstFrameId
                ? "图生视频"
                : "文生视频"}{" "}
            · {state.draft.resolution} · {state.draft.duration} 秒 · {(() => {
              // 底栏展示的比例必须与实际提交值一致（图生恒为自动，
              // 文生回落具体比例），不能在扣费确认处误导用户。
              const submitted = resolveSubmittedRatio(
                resolveVideoMode(
                  state.page,
                  Boolean(firstFrameId),
                  Boolean(state.draft.tailFrameId),
                ),
                state.draft.ratio,
              );
              return submitted === "adaptive" ? "自动" : submitted;
            })()}
          </strong>
        </div>
        {generationActions}
      </div>
    </section>
  );
}

function PromptTutorialButton() {
  // 教程链接走管理端展示配置（prompt_tutorial_url）；未配置/读取失败弹
  // 「敬请期待」占位弹窗（用户拍板 2026-11-15：正式链接就绪前不上外链）。
  const [pending, setPending] = useState(false);
  const [placeholderOpen, setPlaceholderOpen] = useState(false);
  return (
    <>
      <button
        className="creation-prompt-tutorial"
        disabled={pending}
        type="button"
        onClick={() => {
          setPending(true);
          void (async () => {
            try {
              const url = await fetchDisplaySetting("prompt_tutorial_url");
              if (url) {
                window.open(url, "_blank", "noopener,noreferrer");
              } else {
                setPlaceholderOpen(true);
              }
            } finally {
              setPending(false);
            }
          })();
        }}
      >
        <Icon aria-hidden="true" name="info" size={14} />
        提示词教程
      </button>
      {placeholderOpen ? (
        <StudioDialog
          title="提示词教程"
          onClose={() => setPlaceholderOpen(false)}
        >
          <p className="oral-dialog-intro">
            教程整理中，敬请期待。正式教程上线后，这里会直接打开教程文档。
          </p>
          <footer className="oral-dialog-actions">
            <Button variant="primary" onClick={() => setPlaceholderOpen(false)}>
              知道了
            </Button>
          </footer>
        </StudioDialog>
      ) : null}
    </>
  );
}

function PersonIdentity({ person }: { person?: StudioPerson }) {
  const { openPicker, user } = useStudio();
  const readOnly = user.role === "auditor";
  return (
    <div className="creation-identity-row">
      {person ? (
        <>
          <span>人物 IP</span>
          <strong>
            {person.name} · {person.role}
          </strong>
        </>
      ) : null}
      <Button
        variant="outline"
        disabled={readOnly}
        onClick={() => openPicker("person")}
      >
        更换 IP
      </Button>
    </div>
  );
}

function avatarDisplayName(person: StudioPerson | undefined, name: string) {
  if (!person || name.startsWith(person.name)) return name;
  return `${person.name} · ${name}`;
}

export function OralPage() {
  const {
    state,
    data,
    patchDraft,
    navigate,
    openPicker,
    saveDraft,
    requestGeneration,
    confirmFinalDraft,
    user,
  } = useStudio();
  const readOnly = user.role === "auditor";
  const person = activePerson(data.people, state.draft.ipId);
  const avatar = person?.avatars.find(
    (item) =>
      item.id === state.draft.avatarId &&
      item.ready &&
      item.origin === "视频制作",
  );
  const voice = person?.voices.find(
    (item) => item.id === state.draft.voiceId && item.confirmed,
  );
  const scriptReady = Boolean(
    state.draft.script.confirmed && state.draft.script.text.trim(),
  );
  const ready = Boolean(person && avatar && voice && scriptReady);
  const avatarReady = Boolean(avatar);
  const voiceReady = Boolean(voice);
  const journeyDone: [boolean, boolean, boolean] = [
    avatarReady,
    voiceReady,
    scriptReady,
  ];
  const journeyStep: 1 | 2 | 3 = journeyDone[0] ? (journeyDone[1] ? 3 : 2) : 1;
  const manage = (page: "person-avatars" | "person-voices") =>
    navigate(page, { returnTo: "oral", selectedPersonId: state.draft.ipId });
  return (
    <section className="creation-page creation-oral oral-composer">
      <header className="creation-heading creation-heading-back">
        <Button
          variant="quiet"
          onClick={() => navigate(state.returnTo ?? "workbench")}
        >
          ← 返回
        </Button>
        <div>
          <h1>数字人口播</h1>
          <p>选好视频分身和自己的声音，让文案成为新口播。</p>
        </div>
      </header>
      <CreationNavigation />
      <OralJourney step={journeyStep} done={journeyDone} />
      <div className="oral-composer-grid">
        <Panel className="oral-source-panel">
          <PersonIdentity person={person} />
          <div
            className={`creation-panel-title-row ${
              avatarReady ? "is-done" : "is-pending"
            }`}
          >
            <span>{avatarReady ? "✓" : "○"} 视频分身</span>
            <Button
              variant="outline"
              disabled={readOnly}
              onClick={() => openPicker("avatar")}
            >
              更换分身
            </Button>
          </div>
          {avatar ? (
            <>
              <Media
                asset={findAsset(data.assets, avatar.imageId)}
                alt={avatar.name}
                className="creation-avatar-preview"
                presentation="video"
              />
              <div className="creation-avatar-meta">
                <strong>{avatarDisplayName(person, avatar.name)}</strong>
                <small>已就绪 · 真人视频创建</small>
              </div>
              <span className="oral-source-label">
                分身来源预览，成片会按文案和声音重新生成。
              </span>
              <Button variant="quiet" onClick={() => manage("person-avatars")}>
                管理口播分身
              </Button>
            </>
          ) : (
            <Button variant="outline" onClick={() => manage("person-avatars")}>
              去人物库制作口播分身
            </Button>
          )}
          <div className="oral-voice-choice">
            <div
              className={`creation-panel-title-row ${
                voiceReady ? "is-done" : "is-pending"
              }`}
            >
              <span>{voiceReady ? "✓" : "○"} 克隆声音</span>
              <Button
                variant="outline"
                disabled={readOnly}
                onClick={() => openPicker("voice")}
              >
                更换声音
              </Button>
            </div>
            <div className="creation-voice-row">
              <strong>{voice?.name ?? "未选择已确认声音"}</strong>
              <small>{voice ? "已试听确认" : "需在声音档案中试听确认"}</small>
            </div>
            {voice?.url ? (
              <audio
                controls
                preload="none"
                src={voice.url}
                aria-label={`${voice.name}试听`}
              >
                <track kind="captions" label="声音样本" />
              </audio>
            ) : null}
            <Button variant="quiet" onClick={() => manage("person-voices")}>
              管理声音
            </Button>
          </div>
        </Panel>
        <Panel className="oral-script-panel">
          <div className="oral-panel-heading">
            <h2>口播文案</h2>
            {/* 文案从文案工坊带入后允许就地确认终稿，不再强迫用户跳回工坊。 */}
            {!scriptReady && state.draft.script.text.trim() ? (
              <Button
                variant="outline"
                disabled={readOnly}
                onClick={() => confirmFinalDraft()}
              >
                确认终稿
              </Button>
            ) : null}
          </div>
          <div className="creation-readonly-script">
            <p>{state.draft.script.text || "去文案工坊填写并确认口播文案。"}</p>
            <button
              type="button"
              onClick={() => navigate("copy", { returnTo: "oral" })}
            >
              去文案工坊修改
            </button>
          </div>
          <div className="creation-style-controls">
            <span>标准口播</span>
            <span>字幕</span>
            <Button
              disabled={readOnly}
              variant={!state.draft.subtitles ? "outline" : "quiet"}
              onClick={() => patchDraft({ subtitles: false })}
            >
              不添加
            </Button>
            <Button
              disabled={readOnly}
              variant={state.draft.subtitles ? "outline" : "quiet"}
              onClick={() => patchDraft({ subtitles: true })}
            >
              添加
            </Button>
          </div>
          <footer className="creation-action-bar">
            <Button variant="outline" disabled={readOnly} onClick={saveDraft}>
              保存草稿
            </Button>
            <Button
              variant="primary"
              disabled={readOnly || !ready}
              onClick={() => requestGeneration("数字人口播")}
            >
              生成口播视频
            </Button>
          </footer>
        </Panel>
      </div>
    </section>
  );
}
