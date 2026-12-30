import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import {
  archiveGenerationTask,
  type CustomerProfile,
  createGenerationResultPreviewUrl,
  createGenerationTaskPreviewUrl,
  customerVisibleErrorMessage,
  DIRECT_RESULT_RETENTION_HINT,
  getAssetDownloadUrl,
  getMaterialBatchPreviews,
  getOralResultLink,
  getStudioNotificationPreferences,
  isResultUrlExpired,
  RESULT_URL_EXPIRED_MESSAGE,
  resolveViralLink,
  updateStudioNotificationPreferences,
} from "../api";
import { VideoPreview } from "../VideoPreview";
import previewStyles from "../video-preview.css?inline";
import { AdaptiveReplicaControl } from "./ContentPages";
import {
  CopyExtractionAction,
  copyQuoteText,
  useCopyExtractionTask,
  useCopyQuote,
} from "./CopyExtractionControls";
import { useStudio } from "./context";
import { LocalPublishAccountsPanel as PublishAccountsPanel } from "./LocalPublishAccountsPanel";
import {
  applyTaskEdit,
  cancelStudioTask,
  detailTask,
  downloadStudioTaskResult,
  findBatch,
  loadMoreGenerationTasks,
  loadMoreOralTasks,
  loadMoreReplicaTasks,
  loadStudioTaskDetail,
  loadTaskPreview,
  mergeGenerationPage,
  mergeTaskHistory,
  readVideoDuration,
  removeStudioGenerationTask,
  renameStudioGenerationTask,
  retryStudioTask,
  studioTask,
  studioVideoFromViral,
  updateTaskDetail,
  uploadWorkbenchSourceVideo,
} from "./live";
import {
  createDraft,
  draftFromTask,
  sourceDraft,
  withUploadedSource,
} from "./state";
import {
  isGenerationTask,
  replicaDeliverySyncLabel,
  taskBackendId,
  taskHasDeliverable,
  taskIsActive,
  taskNeedsCustomer,
  taskNeedsRefresh,
} from "./taskResults";
import type {
  CopyExtractionOptions,
  ReplicaSource,
  StudioAsset,
  StudioPage,
  StudioStore,
  StudioTask,
  StudioVideo,
} from "./types";
import {
  Button,
  Empty,
  Field,
  FilterSelect,
  formatTaskTime,
  Hint,
  Icon,
  Media,
  Panel,
  StudioDialog,
  Tabs,
} from "./ui";
import { ViralRecommendations } from "./ViralRecommendations";
import { extractLocalVideoAudio } from "./viralCache";
import {
  clearViralImportIdempotencyKey,
  enterViralCreation,
  importViralSource,
  viralImportIdempotencyKey,
} from "./viralImport";

const statusNames: Record<StudioTask["status"], string> = {
  running: "生成中",
  queued: "排队中",
  failed: "待处理",
  completed: "已完成",
  partial: "部分完成",
  uncertain: "状态待确认",
  cancelled: "已取消",
};
const EMPTY_REPLICA_ASSET_IDS: string[] = [];

function taskDetailPatch(
  task: StudioTask,
  returnTo: "workbench" | "tasks" | "works",
) {
  return {
    selectedTaskId: task.id,
    selectedTaskKind: task.backendKind,
    selectedTaskBackendId: taskBackendId(task),
    returnTo,
  };
}

/** 任务中心状态列的图标与子文案（与效果图一致：排队中"等待开始"、
 * 待处理"生成失败"），状态待确认保持独立提示避免误导重试。 */
const statusHints: Partial<Record<StudioTask["status"], string>> = {
  queued: "等待开始",
  failed: "生成失败",
  partial: "部分成片未生成成功",
  uncertain: "状态待确认",
};

const statusIcons: Record<StudioTask["status"], string> = {
  running: "clock",
  queued: "clock",
  failed: "warning",
  uncertain: "warning",
  completed: "check",
  partial: "check",
  cancelled: "close",
};

/** 一键复刻里轮到客户操作的三种等待：机器已停，客户不动就一直等。
 * 状态标签与任务详情的说明共用这一份。 */
const pendingActionCopy: Record<
  NonNullable<StudioTask["pendingAction"]>,
  { label: string; button: string; hint: string }
> = {
  first_frame_choice: {
    label: "待你选择首帧",
    button: "去选择首帧",
    hint: "候选首帧已生成，在下方选定一张后自动继续；处理前任务不会继续，也不会新增扣费。",
  },
  storyboard_review: {
    label: "待你确认分镜",
    button: "去确认分镜",
    hint: "分镜一致性校验未通过，去原项目修正并保存后自动继续。",
  },
  confirm_quote: {
    label: "待你确认费用",
    button: "去确认费用",
    hint: "核对本次生成费用并确认后才会开始生成。",
  },
};

function taskHasFirstFrameCandidates(task: StudioTask) {
  return Boolean(task.firstFrame?.candidateAssetIds?.length);
}

/** 等选首帧分两种：候选还在，请客户选定；候选已随人物或源画面变化整体失效，
 * 没有图可选，只能去原项目重新生成。把后者也说成「选定一张」会把客户引向死路
 * （评审 F13）；消息中心与超时告警用的是同一口径。 */
function pendingActionHint(task: StudioTask) {
  const pending = task.pendingAction;
  if (!pending) return undefined;
  if (pending === "first_frame_choice" && !taskHasFirstFrameCandidates(task))
    return "人物或源画面已更新，之前的候选不再可用。请打开原项目重新生成首帧并选定，选定后自动继续；处理前任务不会继续，也不会新增扣费。";
  return pendingActionCopy[pending].hint;
}

function pendingActionButton(task: StudioTask) {
  if (
    task.pendingAction === "first_frame_choice" &&
    !taskHasFirstFrameCandidates(task)
  )
    return "去重新生成首帧";
  return task.pendingAction ? pendingActionCopy[task.pendingAction].button : "";
}

/** 任务详情内嵌的处理卡片（选首帧 / 确认分镜 / 确认费用都在它上面操作）要按
 * 来源找回在途的复刻任务：平台来源给平台与原视频号，本地上传给已导入的素材。
 * 缺来源信息时返回 undefined，调用方退回到只带跳转按钮的入口。 */
const REPLICA_PLATFORM_KEYS = [
  "douyin",
  "wechat_channels",
  "xiaohongshu",
] as const;

function taskReplicaSource(task: StudioTask):
  | {
      video: ReplicaSource;
      uploadedSource?: { projectId: string; assetId: string };
    }
  | undefined {
  const durationMs =
    typeof task.durationSeconds === "number"
      ? task.durationSeconds * 1000
      : undefined;
  if (task.sourcePlatform === "upload") {
    return task.projectId && task.sourceAssetId
      ? {
          video: { id: task.id, title: task.title, durationMs },
          uploadedSource: {
            projectId: task.projectId,
            assetId: task.sourceAssetId,
          },
        }
      : undefined;
  }
  const platformKey = REPLICA_PLATFORM_KEYS.find(
    (key) => key === task.sourcePlatform,
  );
  return platformKey && task.sourceVideoId
    ? {
        video: {
          id: task.id,
          title: task.title,
          durationMs,
          platformKey,
          nativeId: task.sourceVideoId,
        },
      }
    : undefined;
}

function Status({ task, withIcon }: { task: StudioTask; withIcon?: boolean }) {
  const pending = task.pendingAction;
  return (
    <span className={`studio-status studio-status--${task.status}`}>
      {withIcon && (
        <Icon name={pending ? "warning" : statusIcons[task.status]} size={16} />
      )}
      {replicaDeliverySyncLabel(task) ??
        (pending ? pendingActionCopy[pending].label : statusNames[task.status])}
      {task.progress !== undefined && task.status === "running"
        ? ` ${task.progress}%`
        : ""}
    </span>
  );
}

function taskFreshness(task: StudioTask) {
  if (!task.updatedAt || !taskNeedsRefresh(task)) return;
  if (Date.now() - Date.parse(task.updatedAt) > 120_000)
    return `${task.syncUnavailable ? "进度暂未同步 · " : ""}上次进展 ${formatTaskTime(task.updatedAt)}`;
}

function StatusCell({
  task,
  freshness,
}: {
  task: StudioTask;
  freshness?: string;
}) {
  if (replicaDeliverySyncLabel(task)) return <Status task={task} />;
  const firstFrameProgress =
    task.firstFrame && task.firstFrame.generatedCount > 0
      ? `已检查 ${task.firstFrame.checkedCount}/${task.firstFrame.generatedCount} 张首帧`
      : undefined;
  const stageKnown =
    Number.isInteger(task.progressStep) &&
    Number.isInteger(task.progressTotal) &&
    (task.progressStep ?? 0) > 0 &&
    (task.progressTotal ?? 0) > 0 &&
    (task.progressStep ?? 0) <= (task.progressTotal ?? 0);
  const stageText = stageKnown
    ? `第 ${task.progressStep}/${task.progressTotal} 步${task.progressLabel ? ` · ${task.progressLabel}` : ""}`
    : undefined;
  const hint =
    task.failure?.message ||
    (!stageText && !firstFrameProgress ? task.progressLabel : undefined) ||
    (!firstFrameProgress ? statusHints[task.status] : undefined);
  return (
    <div className="studio-status-cell">
      <Status task={task} withIcon />
      {stageText && (
        <div className="studio-task-stage">
          <small>{stageText}</small>
          <span
            aria-label={stageText}
            aria-valuemax={task.progressTotal}
            aria-valuemin={1}
            aria-valuenow={task.progressStep}
            className="studio-task-stage-points"
            role="progressbar"
          >
            {Array.from(
              { length: task.progressTotal ?? 0 },
              (_, index) => index + 1,
            ).map((step) => (
              <i
                className={step <= (task.progressStep ?? 0) ? "is-reached" : ""}
                key={step}
              />
            ))}
          </span>
        </div>
      )}
      {firstFrameProgress && <small>{firstFrameProgress}</small>}
      {freshness && <small>{freshness}</small>}
      {hint && <small>{hint}</small>}
    </div>
  );
}

function withTaskResult(
  current: StudioStore,
  task: StudioTask,
  asset: StudioAsset,
  prepend = false,
): StudioStore {
  const previous = current.taskFacts?.previews?.[task.id];
  const assets = prepend
    ? [asset, ...current.assets.filter((item) => item.id !== asset.id)]
    : current.assets.some((item) => item.id === asset.id)
      ? current.assets.map((item) => (item.id === asset.id ? asset : item))
      : [...current.assets, asset];
  return {
    ...current,
    assets,
    taskFacts: {
      ...current.taskFacts,
      previews: {
        ...current.taskFacts?.previews,
        [task.id]: {
          batchId: task.batchId,
          previous:
            previous && previous.resultId === task.resultId
              ? previous.previous
              : task.resultId,
          resultId: asset.id,
          generationTaskId: asset.generationTaskId,
        },
      },
    },
  };
}

function WorkbenchWorks() {
  const { data, navigate, notify, review, updateData, user } = useStudio();
  const work = data.tasks
    .filter(taskHasDeliverable)
    .sort(
      (left, right) =>
        (Date.parse(right.submitted) || 0) - (Date.parse(left.submitted) || 0),
    )
    .slice(0, 3);
  const active = data.tasks.filter(taskNeedsRefresh);
  const thumbnailIds = work
    .flatMap((task) => (task.resultId && !task.poster ? [task.resultId] : []))
    .sort()
    .join(",");
  const [thumbnails, setThumbnails] = useState<Record<string, string>>({});
  useEffect(() => {
    if (review || !user.id || !thumbnailIds) return;
    const controller = new AbortController();
    void getMaterialBatchPreviews(
      user.id,
      thumbnailIds.split(",").map((id) => ({ id, populate: false })),
      { signal: controller.signal },
    )
      .then((result) => {
        if (!controller.signal.aborted) setThumbnails(result.thumbnails);
      })
      .catch(() => {
        // 封面缺失时仍可从任务详情查看成片。
      });
    return () => controller.abort();
  }, [review, thumbnailIds, user.id]);

  const publishRequest = useRef(0);
  const publishPending = useRef(false);
  const [publishingTaskId, setPublishingTaskId] = useState<string>();
  useEffect(
    () => () => {
      publishRequest.current += 1;
    },
    [],
  );
  const preparePublish = async (task: StudioTask) => {
    if (publishPending.current || review || user.role === "auditor") return;
    publishPending.current = true;
    const request = ++publishRequest.current;
    setPublishingTaskId(task.id);
    try {
      const asset = await loadTaskPreview(task);
      if (request !== publishRequest.current) return;
      if (!asset?.saved) {
        navigate("task-detail", taskDetailPatch(task, "workbench"));
        notify("请在任务详情保存成片后再发布。");
        return;
      }
      updateData((current) => withTaskResult(current, task, asset, true));
      navigate("publishing", { selectedAssetId: asset.id });
    } catch (error) {
      if (request === publishRequest.current)
        notify(
          customerVisibleErrorMessage(
            error,
            "成片暂不可用，请从任务详情重试。",
          ),
        );
    } finally {
      if (request === publishRequest.current) {
        publishPending.current = false;
        setPublishingTaskId(undefined);
      }
    }
  };

  return (
    <section
      className="studio-panel studio-home-works"
      aria-labelledby="studio-home-works-title"
    >
      <div className="studio-home-section-heading">
        <h2 id="studio-home-works-title">我的成片</h2>
        <Button variant="quiet" onClick={() => navigate("works")}>
          查看全部成片
        </Button>
      </div>
      {work.length ? (
        <>
          <p className="studio-works-summary">
            最近 {work.length} 条成片记录
            {active.length ? ` · ${active.length} 个任务进行中` : ""}
          </p>
          <div className="studio-works-grid">
            {work.map((task) => {
              const poster =
                task.poster || (task.resultId && thumbnails[task.resultId]);
              const copyCount = task.deliverableCount ?? 0;
              return (
                <article className="studio-work-card" key={task.id}>
                  <button
                    type="button"
                    className="studio-work-cover"
                    aria-label={`查看成片：${task.title}`}
                    onClick={() =>
                      navigate(
                        "task-detail",
                        taskDetailPatch(task, "workbench"),
                      )
                    }
                  >
                    <VideoPreview
                      fitContainer
                      poster={poster || undefined}
                      fallback={<Icon name="video" size={28} />}
                    />
                    <span className="studio-work-play" aria-hidden="true">
                      ▶
                    </span>
                    <span className="studio-work-type">{task.type}</span>
                  </button>
                  <div className="studio-work-body">
                    <strong className="studio-work-title" title={task.title}>
                      {task.title}
                    </strong>
                    <div className="studio-work-meta">
                      <Status task={task} />
                      {copyCount > 1 ? (
                        <span className="studio-work-count">
                          {copyCount} 支成片
                        </span>
                      ) : null}
                      {task.submitted ? (
                        <span className="studio-work-time">
                          {formatTaskTime(task.submitted)}
                        </span>
                      ) : null}
                    </div>
                    <div className="studio-work-actions">
                      <Button
                        variant="quiet"
                        onClick={() =>
                          navigate(
                            "task-detail",
                            taskDetailPatch(task, "workbench"),
                          )
                        }
                      >
                        查看详情
                      </Button>
                      {!review && user.role !== "auditor" && task.resultId ? (
                        <Button
                          aria-label={`发布成片：${task.title}`}
                          disabled={publishingTaskId !== undefined}
                          onClick={() => void preparePublish(task)}
                          variant="outline"
                        >
                          {publishingTaskId === task.id
                            ? "读取成片…"
                            : "去发布"}
                        </Button>
                      ) : null}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        </>
      ) : (
        <div className="studio-home-empty-card" role="status">
          <strong>{data.loading ? "正在读取成片…" : "还没有成片"}</strong>
          {!data.loading ? (
            <>
              <span>粘贴链接或上传视频，开始第一支创作。</span>
              <Button variant="outline" onClick={() => navigate("replica")}>
                开始创作
              </Button>
            </>
          ) : null}
        </div>
      )}
      {active.length ? (
        <button
          type="button"
          className="studio-home-progress"
          onClick={() => navigate("tasks")}
        >
          <span>
            生成中{" "}
            {
              active.filter(
                (task) => task.status === "running" && !task.pendingAction,
              ).length
            }
            {" · "}
            排队 {active.filter((task) => task.status === "queued").length}
            {active.some(
              (task) => task.status === "uncertain" && !task.pendingAction,
            ) && " · 有任务待核对"}
            {active.some((task) => task.pendingAction) && " · 有任务待你处理"}
          </span>
          {/* 轮到客户操作的排在前面：横幅只放两条，被挤出去就等于没提醒。 */}
          {[...active]
            .sort(
              (left, right) =>
                Number(Boolean(right.pendingAction)) -
                Number(Boolean(left.pendingAction)),
            )
            .slice(0, 2)
            .map((task) => (
              <span key={task.id} className="studio-home-progress-item">
                <span title={task.title}>{task.title}</span>
                <Status task={task} />
              </span>
            ))}
          <Icon name="chevron" />
        </button>
      ) : null}
    </section>
  );
}

export function WorkbenchPage() {
  const studio = useStudio();
  const {
    requireLogin,
    data,
    user,
    review,
    navigate,
    openLive,
    notify,
    patchDraft,
    patchState,
    updateData,
    state,
    extractScriptFromUpload,
  } = studio;
  const accountId = user.id || "anonymous";
  const uploadAbortRef = useRef<AbortController | null>(null);
  const linkOperationRef = useRef(0);
  const accountGenerationRef = useRef({ accountId, generation: 0 });
  if (accountGenerationRef.current.accountId !== accountId) {
    linkOperationRef.current += 1;
    accountGenerationRef.current = {
      accountId,
      generation: accountGenerationRef.current.generation + 1,
    };
  }
  const accountContextKey = `${accountId}:${accountGenerationRef.current.generation}`;
  const [sourceLinkState, setSourceLinkState] = useState({
    accountContextKey,
    value: "",
  });
  const sourceLink =
    sourceLinkState.accountContextKey === accountContextKey
      ? sourceLinkState.value
      : "";
  const [uploadState, setUpload] = useState<{
    accountContextKey: string;
    name: string;
    progress: number;
    error: string;
    projectId: string | null;
    completed: boolean;
    assetId?: string;
    durationSeconds?: number;
  } | null>(null);
  const upload =
    uploadState?.accountContextKey === accountContextKey &&
    (!uploadState.completed ||
      (uploadState.assetId === state.draft.sourceAssetId &&
        uploadState.projectId === state.draft.projectId))
      ? uploadState
      : null;
  const uploadedProjectId = state.draft.projectId;
  const uploadedAssetId = state.draft.sourceAssetId;
  const uploadedDuration = state.draft.sourceDurationSeconds;
  const [resolvedCopy, setResolvedCopy] = useState<{
    accountContextKey: string;
    link: string;
    video: StudioVideo;
    key: string;
  }>();
  const linkCopy =
    resolvedCopy?.accountContextKey === accountContextKey &&
    resolvedCopy.link === sourceLink.trim()
      ? resolvedCopy
      : undefined;
  const linkVideo = linkCopy?.video;
  const existingCopy = useCopyExtractionTask(
    accountContextKey,
    review || requireLogin || user.role === "auditor"
      ? undefined
      : linkVideo?.platformKey && linkVideo.nativeId
        ? { platform: linkVideo.platformKey, videoId: linkVideo.nativeId }
        : !sourceLink.trim() && uploadedProjectId && uploadedAssetId
          ? { projectId: uploadedProjectId, assetId: uploadedAssetId }
          : undefined,
  );
  const copyDuration = sourceLink.trim()
    ? (linkVideo?.durationMs ?? 0) / 1000
    : uploadedDuration;
  const copyPrice = useCopyQuote(
    accountContextKey,
    "asr",
    !review && !requireLogin && (sourceLink.trim() || uploadedAssetId)
      ? copyDuration && copyDuration > 0
        ? copyDuration
        : 1
      : undefined,
  );
  const linkPrice = useCopyQuote(
    accountContextKey,
    "link_resolution",
    !review && !requireLogin && sourceLink.trim() ? 1 : undefined,
  );
  const uploadedSource =
    !review &&
    user.role !== "auditor" &&
    !sourceLink.trim() &&
    (!upload || upload.completed) &&
    uploadedProjectId &&
    uploadedAssetId &&
    typeof uploadedDuration === "number" &&
    Number.isFinite(uploadedDuration) &&
    uploadedDuration >= 4
      ? {
          projectId: uploadedProjectId,
          assetId: uploadedAssetId,
          ...(upload?.name ? { sourceFilename: upload.name } : {}),
        }
      : undefined;
  const uploadedVideo: ReplicaSource | undefined = uploadedSource
    ? {
        id: `upload:${uploadedSource.assetId}`,
        title:
          upload?.name ??
          data.assets.find((asset) => asset.id === uploadedSource.assetId)
            ?.name ??
          "上传视频",
        durationMs: Math.ceil((uploadedDuration ?? 0) * 1000),
      }
    : undefined;
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [linkStateValue, setLinkState] = useState<{
    accountContextKey: string;
    status: "idle" | "loading" | "error";
    stage?: "resolve" | "import";
    message?: string;
  }>({ accountContextKey, status: "idle" });
  const linkState =
    linkStateValue.accountContextKey === accountContextKey
      ? linkStateValue
      : ({ accountContextKey, status: "idle" } as const);
  // biome-ignore lint/correctness/useExhaustiveDependencies: 换账号与卸载都必须在新一帧可操作前作废旧链接和上传。
  useLayoutEffect(() => {
    return () => {
      linkOperationRef.current += 1;
      uploadAbortRef.current?.abort();
    };
  }, [accountContextKey]);

  const pendingViralSource = !state.draft.projectId
    ? data.videos.find((video) => video.id === state.draft.sourceId)
    : undefined;
  const begin = async (
    mode: "copy" | "replica",
    overrideLink?: string,
    options?: CopyExtractionOptions,
  ) => {
    if (requireLogin) {
      requireLogin();
      return;
    }
    if (review) {
      navigate(mode);
      return;
    }
    // 直达意图（诊断报告「一键拆解」）带着链接进来：先回填输入框让用户看得见，
    // 再用 override 值发起解析——闭包里的 sourceLink 还是上一帧的旧值。
    const link = (overrideLink ?? sourceLink).trim();
    const existing = options?.task;
    if (mode === "copy" && existing) {
      const source = {
        projectId: existing.project_id,
        sourceAssetId: existing.source_asset_id,
      };
      if (linkVideo)
        enterViralCreation(
          studio,
          "workbench",
          linkVideo,
          mode,
          source,
          options,
        );
      else
        extractScriptFromUpload(
          source.projectId,
          source.sourceAssetId,
          undefined,
          options,
        );
      return;
    }
    if (overrideLink) {
      setSourceLinkState({ accountContextKey, value: overrideLink });
    }
    if (link) {
      if (linkState.status === "loading") return;
      const operation = ++linkOperationRef.current;
      const isCurrent = () => operation === linkOperationRef.current;
      let resolved =
        mode === "copy" && linkCopy?.link === link ? linkCopy : undefined;
      if (!resolved) {
        const action = `link:${link}:${mode}`;
        const key = viralImportIdempotencyKey(accountId, action);
        setLinkState({
          accountContextKey,
          status: "loading",
          stage: "resolve",
        });
        try {
          const resolution = await resolveViralLink(link, mode, key);
          if (!isCurrent()) return;
          const video = studioVideoFromViral(resolution.item);
          updateData((current) => ({
            ...current,
            videos: [
              video,
              ...current.videos.filter(
                (candidate) => candidate.id !== video.id,
              ),
            ],
          }));
          resolved = {
            accountContextKey,
            link,
            video,
            key: resolution.importIdempotencyKey,
          };
          if (mode === "copy") {
            setResolvedCopy(resolved);
            setLinkState({ accountContextKey, status: "idle" });
            return;
          }
        } catch (error) {
          if (!isCurrent()) return;
          const { code, status } = error as { code?: string; status?: number };
          if (
            code !== "VIRAL_LINK_IN_PROGRESS" &&
            code !== "VIRAL_LINK_SUBMISSION_UNCERTAIN" &&
            (code === "VIRAL_LINK_MEDIA_DNS_UNAVAILABLE" ||
              (status !== undefined && status >= 400 && status < 500))
          )
            clearViralImportIdempotencyKey(accountId, action, key);
          setLinkState({
            accountContextKey,
            status: "error",
            message:
              error instanceof Error && error.message.trim()
                ? error.message.trim()
                : "视频链接解析失败，请上传 MP4/MOV 文件。",
          });
          return;
        }
      }
      setLinkState({ accountContextKey, status: "loading", stage: "import" });
      try {
        const source = await importViralSource(
          resolved.video,
          mode,
          accountId,
          isCurrent,
          resolved.key,
        );
        if (source && isCurrent())
          enterViralCreation(
            studio,
            "workbench",
            resolved.video,
            mode,
            source,
            options,
          );
      } catch (error) {
        if (isCurrent())
          notify(error instanceof Error ? error.message : "参考素材导入失败");
      } finally {
        if (isCurrent()) setLinkState({ accountContextKey, status: "idle" });
      }
      return;
    }
    if (upload?.projectId || state.draft.sourceId || state.draft.projectId) {
      // 上传完成的来源已经写进当前草稿：复刻直接进分镜工作区；
      // 文案提取走 script-from-audio 异步管线（抽音轨→转写→回填草稿）。
      if (mode === "replica") {
        navigate("replica");
        return;
      }
      if (options?.restart)
        extractScriptFromUpload(undefined, undefined, undefined, options);
      else extractScriptFromUpload();
      return;
    }
    openLive("projects");
  };
  const handleUploadFile = (file: File) => {
    if (requireLogin) {
      requireLogin();
      return;
    }
    if (!/\.(mp4|mov)$/i.test(file.name)) {
      notify("目前仅支持 MP4 / MOV 视频文件。");
      return;
    }
    uploadAbortRef.current?.abort();
    const abortController = new AbortController();
    const { signal } = abortController;
    uploadAbortRef.current = abortController;
    setUpload({
      accountContextKey,
      name: file.name,
      progress: 0,
      error: "",
      projectId: null,
      completed: false,
    });
    // 上传只保存素材，不触发收费处理。时长随草稿交接：短片进入自动复刻，
    // 长片复用已上传音轨生成口播，不再补传原片或另外创建项目。
    const pickUploadFile = async (): Promise<{
      file: File;
      durationSeconds?: number;
    }> => {
      let duration: number | undefined;
      try {
        duration = await readVideoDuration(file);
      } catch {
        duration = undefined;
      }
      if (signal.aborted || duration === undefined || duration <= 30)
        return { file, durationSeconds: duration };
      notify("正在提取视频音轨…");
      try {
        return {
          file: await extractLocalVideoAudio(file),
          durationSeconds: duration,
        };
      } catch (error) {
        if (signal.aborted) return { file };
        notify(
          error instanceof Error && error.message
            ? `${error.message}（将改为直接上传视频）`
            : "本地音轨提取失败，将改为直接上传视频。",
        );
        return { file, durationSeconds: duration };
      }
    };
    let sourceDurationSeconds: number | undefined;
    let audioOnlyUpload = false;
    void pickUploadFile()
      .then(({ file: uploadFile, durationSeconds: pickedDuration }) => {
        if (signal.aborted) {
          return null;
        }
        sourceDurationSeconds = pickedDuration;
        audioOnlyUpload = uploadFile !== file;
        return uploadWorkbenchSourceVideo(
          uploadFile,
          (progress) => {
            if (signal.aborted) return;
            setUpload((current) =>
              current ? { ...current, progress } : current,
            );
          },
          signal,
          "script",
        );
      })
      .then((uploaded) => {
        if (!uploaded || signal.aborted) return;
        const { projectId, assetId } = uploaded;
        // 原片以服务端实测为准；仅抽音轨时保留原视频时长，避免音轨裁切改变分流。
        const durationSeconds = audioOnlyUpload
          ? (sourceDurationSeconds ?? uploaded.durationSeconds)
          : (uploaded.durationSeconds ?? sourceDurationSeconds);
        setUpload((current) =>
          current
            ? {
                ...current,
                progress: 100,
                projectId,
                assetId,
                durationSeconds,
                completed: true,
              }
            : current,
        );
        patchDraft(
          {
            ...sourceDraft({ ...uploaded, durationSeconds }),
            copyExtractionSource: { title: file.name },
          },
          { persistNow: true },
        );
        if (uploaded.project || uploaded.asset)
          updateData((current) => withUploadedSource(current, uploaded));
        notify("视频已上传，来源已加入当前创作。");
      })
      .catch((error) => {
        if (signal.aborted) return;
        setUpload((current) =>
          current
            ? {
                ...current,
                error:
                  error instanceof Error && error.message.trim()
                    ? error.message.trim()
                    : "上传失败，请重试。",
              }
            : current,
        );
      });
  };
  // 诊断报告「一键拆解」直达：消费一次就清掉，避免换页/重渲染重复发起。
  const consumedReplicateIntentRef = useRef<string | null>(null);
  const replicateIntentLink = state.replicateIntentLink;
  // biome-ignore lint/correctness/useExhaustiveDependencies: 直达意图只在链接值变化时消费一次；begin/patchState 是当帧闭包，纳入依赖会重复发起拆解
  useEffect(() => {
    if (
      !replicateIntentLink ||
      consumedReplicateIntentRef.current === replicateIntentLink
    ) {
      return;
    }
    const accountScope = accountGenerationRef.current;
    let cancelled = false;
    // StrictMode 首轮会立即清理；等清理结束再消费，避免把唯一请求先作废。
    queueMicrotask(() => {
      if (cancelled || accountScope !== accountGenerationRef.current) return;
      consumedReplicateIntentRef.current = replicateIntentLink;
      patchState({ replicateIntentLink: undefined });
      void begin("replica", replicateIntentLink);
    });
    return () => {
      cancelled = true;
    };
  }, [replicateIntentLink]);
  // 账号主页链接粘进"视频复刻"输入框时，直接引导到账号诊断，避免"没有可用视频"的报错。
  const accountLinkInInput = /douyin\.com\/user\/[A-Za-z0-9_-]{20,}/.test(
    sourceLink,
  );
  return (
    <section className="studio-home">
      <h2 className="studio-home-page-title">工作台</h2>
      <div className="studio-home-creation">
        <header className="studio-hero">
          <h1>
            粘贴爆款链接，<strong>开始视频复刻</strong>
          </h1>
        </header>
        <div className="studio-start">
          <div className="studio-source-input">
            <button
              type="button"
              className="studio-upload-icon"
              aria-label="上传视频"
              onClick={() => {
                if (requireLogin) {
                  requireLogin();
                  return;
                }
                if (review) {
                  notify("审核示例不执行真实上传。");
                  return;
                }
                fileInputRef.current?.click();
              }}
            >
              <Icon name="upload" />
            </button>
            <input
              aria-label="视频链接"
              placeholder="粘贴抖音 / 小红书 / 视频号分享链接"
              value={sourceLink}
              onChange={(event) => {
                linkOperationRef.current += 1;
                setSourceLinkState({
                  accountContextKey,
                  value: event.target.value,
                });
                setLinkState({ accountContextKey, status: "idle" });
              }}
            />
            <input
              ref={fileInputRef}
              type="file"
              aria-label="选择视频文件"
              accept=".mp4,.mov,video/mp4,video/quicktime"
              hidden
              onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) handleUploadFile(file);
                event.target.value = "";
              }}
            />
            <CopyExtractionAction
              disabled={
                linkState.status === "loading" ||
                Boolean(upload && !upload.completed)
              }
              task={existingCopy}
              quote={
                copyDuration && copyDuration > 0
                  ? copyPrice?.credits
                  : undefined
              }
              actionLabel={
                sourceLink.trim() && !linkCopy ? "解析链接" : "提取文案"
              }
              onSelect={(restart, task) =>
                void begin("copy", undefined, { restart, task })
              }
            />
            {!uploadedSource && (
              <Button
                disabled={
                  linkState.status === "loading" ||
                  Boolean(upload && !upload.completed)
                }
                variant="primary"
                onClick={() => void begin("replica")}
              >
                <Icon name="play" />
                {linkState.status === "loading" ? "正在解析链接…" : "开始复刻"}
              </Button>
            )}
          </div>
          {(sourceLink.trim() || uploadedAssetId) &&
            !review &&
            !requireLogin && (
              <p className="studio-start-helper copy-extraction-cost">
                {sourceLink.trim() && (
                  <>
                    {linkCopy
                      ? "链接已解析"
                      : linkPrice?.credits === undefined
                        ? "链接解析按次计费"
                        : `链接解析 ${linkPrice.credits} 积分`}{" "}
                    ·{" "}
                  </>
                )}
                {existingCopy?.status === "SUCCEEDED"
                  ? "已有提取文案，查看无需再次扣费"
                  : copyDuration && copyDuration > 0
                    ? copyQuoteText(copyPrice?.credits)
                    : copyPrice?.unitCredits
                      ? `转写 ${copyPrice.unitCredits} 积分/秒，按实际音频时长结算`
                      : copyQuoteText()}
              </p>
            )}
          {uploadedSource && uploadedVideo && (
            <div className="studio-upload-replica">
              {uploadedVideo.durationMs != null &&
                uploadedVideo.durationMs > 30_000 && (
                  <>
                    <Hint>
                      一键口播可以只保留音轨；手动查看镜头需选择原视频。
                    </Hint>
                    <Button onClick={() => navigate("long-replica")}>
                      手动拆解原视频
                    </Button>
                  </>
                )}
              {uploadedVideo.durationMs != null &&
                uploadedVideo.durationMs >= 4_000 &&
                uploadedVideo.durationMs <= 30_000 && (
                  <Button onClick={() => navigate("replica")}>手动复刻</Button>
                )}
              <AdaptiveReplicaControl
                key={`${accountContextKey}:${uploadedVideo.id}`}
                video={uploadedVideo}
                uploadedSource={uploadedSource}
              />
            </div>
          )}
          {upload && (
            <p className="studio-upload-status" role="status">
              {upload.error
                ? `上传失败：${upload.error}`
                : upload.completed
                  ? `已上传：${upload.name}`
                  : `正在上传 ${upload.name}… ${upload.progress}%`}
            </p>
          )}
          <p className="studio-start-helper">
            支持抖音、小红书和视频号的分享链接，也可上传 MP4 或 MOV 文件。
          </p>
          {accountLinkInInput ? (
            <p className="studio-start-helper">
              这是账号主页链接，不是单条视频。
              <button
                type="button"
                className="studio-link-action"
                onClick={() =>
                  navigate("account-diagnosis", {
                    accountDiagnosisInput: sourceLink,
                  })
                }
              >
                去做账号诊断 →
              </button>
            </p>
          ) : (
            <p className="studio-start-helper">
              已有账号？
              <button
                type="button"
                className="studio-link-action"
                onClick={() => navigate("account-diagnosis")}
              >
                诊断我的账号 →
              </button>
            </p>
          )}
          {linkState.status === "loading" && (
            <p className="studio-upload-status" role="status">
              {linkState.stage === "import"
                ? "链接解析成功，正在导入视频素材并建立项目，请稍候…"
                : "正在解析链接并转存视频素材，通常十几秒内完成…"}
            </p>
          )}
          {linkState.status === "error" && (
            <p className="viral-media-status is-error" role="alert">
              {linkState.message}
            </p>
          )}
          {pendingViralSource && (
            <p className="studio-upload-status" role="status">
              已选参考：{pendingViralSource.title}。请上传该视频的 MP4 或 MOV
              文件， 上传完成后点击“提取文案”。
            </p>
          )}
        </div>
      </div>
      {/* 两列工作台：左侧爆款精选，右侧我的成片和常用工具。
          爆款池与成片空态均对未登录访客可见；未登录的点击由 requireLogin 引导。 */}
      <div className="studio-home-split">
        <ViralRecommendations />
        <WorkbenchWorks key={`${review}:${accountId}`} />
        <WorkbenchTools key={`tools:${review}:${accountId}`} />
      </div>
    </section>
  );
}

/** 常用工具：四类创作入口 + 空白创作，登录与未登录（引导登录）都可见。 */
const TOOL_ENTRIES: ReadonlyArray<
  [page: StudioPage, title: string, icon: string, blurb: string]
> = [
  ["replica", "视频创作", "video", "导入爆款，AI 拆解分镜与文案"],
  ["replacement", "人物置换", "person", "用数字分身替换视频人物"],
  ["video", "视频生成", "sparkles", "按提示词直接生成视频"],
  ["oral", "数字人口播", "audio", "数字人+克隆声音出成片"],
];

function WorkbenchTools() {
  const { navigate, patchState, discardSavedDraft } = useStudio();
  return (
    <section
      className="studio-panel studio-home-tools"
      aria-labelledby="studio-home-tools-title"
    >
      <div className="studio-home-section-heading">
        <h2 id="studio-home-tools-title">常用工具</h2>
      </div>
      <div className="studio-tools-grid">
        {TOOL_ENTRIES.map(([page, title, icon, blurb]) => (
          <button
            key={page}
            type="button"
            className="studio-tool-card"
            aria-label={title}
            onClick={() => navigate(page)}
          >
            <span className="studio-tool-icon">
              <Icon name={icon} size={22} />
            </span>
            <strong>{title}</strong>
            <small>{blurb}</small>
          </button>
        ))}
        {/* 空白创作同时放弃云端旧草稿，避免再次进入时弹出恢复提示。 */}
        <button
          type="button"
          className="studio-tool-card studio-tool-card--quiet"
          aria-label="空白创作"
          onClick={() => {
            patchState({ draft: createDraft() });
            discardSavedDraft();
            navigate("replica");
          }}
        >
          <span className="studio-tool-icon">
            <Icon name="plus" size={22} />
          </span>
          <strong>空白创作</strong>
          <small>从零开始自由编排</small>
        </button>
      </div>
    </section>
  );
}

const TaskRow = memo(function TaskRow({
  task,
  submitted,
  freshness,
  userId,
  editor,
  cancelling,
  removing,
  startRename,
  openTask,
  cancelTask,
  setPendingRemoveId,
}: {
  task: StudioTask;
  submitted: string;
  freshness?: string;
  userId: string;
  editor?: {
    draft: string;
    saving: boolean;
    valid: boolean;
    change: (name: string) => void;
    close: () => void;
    save: () => Promise<void>;
  };
  cancelling: boolean;
  removing: boolean;
  startRename: (task: StudioTask) => void;
  openTask: (task: StudioTask) => void;
  cancelTask: (task: StudioTask) => Promise<void>;
  setPendingRemoveId: (id: string) => void;
}) {
  return (
    <tr>
      <td>
        <div className="studio-task-name">
          {task.poster ? (
            <VideoPreview
              className="studio-task-thumb"
              fitContainer
              poster={task.poster}
            />
          ) : (
            <span aria-hidden="true" className="studio-task-thumb is-empty">
              <Icon name="video" size={16} />
            </span>
          )}
          {editor ? (
            <input
              aria-label={`重命名 ${task.title}`}
              maxLength={120}
              defaultValue={editor.draft}
              onChange={(event) => editor.change(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") void editor.save();
                if (event.key === "Escape") editor.close();
              }}
            />
          ) : (
            <span className="studio-task-title-copy">
              <strong className="studio-task-title-text">{task.title}</strong>
              {task.backendKind === "replica_pipeline" && (
                <small className="studio-task-title-meta">
                  一键复刻
                  {task.sourceLabel ? ` · ${task.sourceLabel}` : ""}
                  {task.durationSeconds
                    ? ` · ${Math.round(task.durationSeconds)} 秒`
                    : ""}
                </small>
              )}
            </span>
          )}
        </div>
      </td>
      <td>{task.type}</td>
      <td>
        <StatusCell task={task} freshness={freshness} />
      </td>
      <td>{submitted}</td>
      <td>
        <div className="studio-task-actions">
          {isGenerationTask(task) &&
            (editor ? (
              <>
                <Button
                  variant="quiet"
                  disabled={editor.saving || !editor.valid}
                  onClick={() => void editor.save()}
                >
                  {editor.saving ? "保存中…" : "保存名称"}
                </Button>
                <Button
                  variant="quiet"
                  disabled={editor.saving}
                  onClick={() => editor.close()}
                >
                  取消
                </Button>
              </>
            ) : (
              <Button variant="quiet" onClick={() => startRename(task)}>
                重命名
              </Button>
            ))}
          {task.status === "queued" &&
          task.backendKind !== "replica_pipeline" &&
          (task.backendKind !== "oral_task" ||
            task.backendStatus === "QUEUED") &&
          // 委派项目里他人提交的批次只能查看，取消（释放对方预扣）仅限提交者。
          (!task.createdByUserId ||
            !userId ||
            task.createdByUserId === userId) ? (
            <Button
              variant="quiet"
              disabled={cancelling}
              onClick={() => void cancelTask(task)}
            >
              {cancelling ? "取消中…" : "取消任务"}
            </Button>
          ) : (
            <Button variant="quiet" onClick={() => openTask(task)}>
              {taskHasDeliverable(task) ? "查看结果" : "查看详情"}
            </Button>
          )}
          {/* 两类任务都有账号级隐藏接口：仅从列表移除，不取消任务。 */}
          {(task.backendKind === "generation_batch" ||
            task.backendKind === "oral_task") &&
            !editor && (
              <Button
                variant="quiet"
                disabled={removing}
                onClick={() => setPendingRemoveId(task.id)}
              >
                删除
              </Button>
            )}
        </div>
      </td>
    </tr>
  );
});

export function TasksPage({ worksOnly = false }: { worksOnly?: boolean }) {
  const {
    captureAccount,
    data,
    navigate,
    openLive,
    review,
    notify,
    refresh,
    updateData,
    user,
  } = useStudio();
  const [status, setStatus] = useState<
    "all" | "active" | "attention" | "completed"
  >("all");
  const [kind, setKind] = useState("全部");
  const [cancellingId, setCancellingId] = useState<string | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  // 筛选隐藏输入框后仍可恢复草稿，只有保存按钮的可用性变化才需要重绘列表。
  const renameDraft = useRef("");
  const [canSaveName, setCanSaveName] = useState(false);
  const changeName = useCallback((value: string) => {
    renameDraft.current = value;
    setCanSaveName(Boolean(value.trim()));
  }, []);
  const startRename = useCallback(
    (task: StudioTask) => {
      setRenamingId(task.id);
      changeName(task.title);
    },
    [changeName],
  );
  const openTask = useCallback(
    (task: StudioTask) => {
      navigate(
        "task-detail",
        taskDetailPatch(task, worksOnly ? "works" : "tasks"),
      );
    },
    [navigate, worksOnly],
  );
  const [renameSavingId, setRenameSavingId] = useState<string | null>(null);
  const [pendingRemoveId, setPendingRemoveId] = useState<string>();
  const pendingRemove = pendingRemoveId
    ? data.tasks.find(
        (task) =>
          task.id === pendingRemoveId &&
          (task.backendKind === "generation_batch" ||
            task.backendKind === "oral_task"),
      )
    : undefined;
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [loadingHistory, setLoadingHistory] = useState<
    "generation" | "replica" | "oral" | null
  >(null);
  // biome-ignore lint/correctness/useExhaustiveDependencies: 换号后立即释放旧账号占用的翻页按钮。
  useLayoutEffect(() => {
    setLoadingHistory(null);
    setPendingRemoveId(undefined);
  }, [user.id]);
  // 页签和分页统计只随任务快照变化，切换筛选时沿用原顺序。
  const { byStatus, generationCount, replicaCount } = useMemo(() => {
    const byStatus = {
      all: data.tasks,
      active: [] as StudioTask[],
      attention: [] as StudioTask[],
      completed: [] as StudioTask[],
      works: [] as StudioTask[],
    };
    let generationCount = 0;
    let replicaCount = 0;
    for (const task of data.tasks) {
      const state = task.status;
      if (taskIsActive(task)) byStatus.active.push(task);
      // 轮到客户操作的复刻机器已停：归「待处理」，不占「进行中」。
      else if (
        state === "failed" ||
        state === "uncertain" ||
        taskNeedsCustomer(task)
      )
        byStatus.attention.push(task);
      else if (state === "completed" || state === "partial")
        byStatus.completed.push(task);
      if (worksOnly && taskHasDeliverable(task)) byStatus.works.push(task);
      if (task.backendKind === "generation_batch") generationCount++;
      if (task.backendKind === "replica_pipeline") replicaCount++;
    }
    return { byStatus, generationCount, replicaCount };
  }, [data.tasks, worksOnly]);
  const activeCount = byStatus.active.length;
  const attentionCount = byStatus.attention.length;
  const matches = byStatus[worksOnly ? "works" : status];
  const kindItems = useMemo(() => {
    const counts = {
      全部: matches.length,
      视频复刻: 0,
      视频生成: 0,
      数字人口播: 0,
      人物置换: 0,
    };
    for (const task of matches) counts[task.type]++;
    return Object.entries(counts).map(([id, count]) => ({
      id,
      label: id === "全部" ? "全部类型" : id,
      count,
    }));
  }, [matches]);
  const tasks = useMemo(
    () =>
      kind === "全部" ? matches : matches.filter((task) => task.type === kind),
    [matches, kind],
  );
  const generationRequest = useRef(0);
  const generationPage = data.pagination?.generationTasks;
  const replicaPage = data.pagination?.replicaTasks;
  const oralPage = data.pagination?.oralTasks;
  const loadHistory = async (source: "generation" | "replica" | "oral") => {
    if (review || loadingHistory) return;
    const currentAccount = captureAccount?.() ?? (() => true);
    const labels = {
      generation: "普通批次",
      replica: "复刻任务",
      oral: "口播任务",
    };
    setLoadingHistory(source);
    try {
      if (source === "generation") {
        if (!generationPage?.nextCursor) return;
        const request = ++generationRequest.current;
        const page = await loadMoreGenerationTasks(generationPage.nextCursor);
        if (currentAccount() && generationRequest.current === request) {
          updateData((current) =>
            current.pagination?.generationTasks?.nextCursor ===
            generationPage.nextCursor
              ? mergeGenerationPage(current, page, "append")
              : current,
          );
        }
        return;
      }
      const history =
        source === "oral"
          ? oralPage &&
            oralPage.loaded < oralPage.total && {
              oral: await loadMoreOralTasks(oralPage.loaded),
            }
          : replicaPage?.nextCursor && {
              replica: await loadMoreReplicaTasks(replicaPage.nextCursor),
            };
      if (!history || !currentAccount()) return;
      updateData((current) =>
        currentAccount() ? mergeTaskHistory(current, history) : current,
      );
    } catch (cause) {
      if (!currentAccount()) return;
      notify(
        cause instanceof Error && cause.message.trim()
          ? cause.message
          : `加载更多${labels[source]}失败，请重试。`,
      );
    } finally {
      if (currentAccount()) setLoadingHistory(null);
    }
  };
  const cancelTask = useCallback(
    async (task: StudioTask) => {
      if (review) {
        notify("审核示例不执行真实取消。");
        return;
      }
      setCancellingId(task.id);
      try {
        const result = await cancelStudioTask(task);
        notify(
          result.billingStatus === "RELEASED" ||
            result.billingStatus === "RELEASE"
            ? "任务已取消，暂扣的积分已退回。"
            : result.billingStatus
              ? "任务已取消，计费状态处理中，请稍后刷新核对。"
              : "任务已取消，请刷新核对计费状态。",
        );
        refresh();
      } catch (error) {
        notify(
          error instanceof Error && error.message.trim()
            ? error.message.trim()
            : "取消失败，请重试。",
        );
      } finally {
        setCancellingId(null);
      }
    },
    [review, notify, refresh],
  );
  const removeTask = async (task: StudioTask) => {
    if (removingId) return;
    setRemovingId(task.id);
    try {
      // 审核示例没有真实批次可隐藏，只做本地移除，保持与人物库删除一致。
      if (!review) await removeStudioGenerationTask(task);
      if (task.backendKind === "generation_batch")
        generationRequest.current += 1;
      updateData((current) =>
        applyTaskEdit(current, task, review ? "hideReview" : "hide"),
      );
      setPendingRemoveId(undefined);
      notify("任务已从列表移除。");
    } catch (cause) {
      notify(
        cause instanceof Error && cause.message.trim()
          ? cause.message.trim()
          : "移除失败，请重试。",
      );
    } finally {
      setRemovingId(null);
    }
  };
  const saveTaskName = async (task: StudioTask) => {
    if (review || renameSavingId) return;
    const name = renameDraft.current.trim();
    if (!name) {
      notify("视频名称不能为空。");
      return;
    }
    setRenameSavingId(task.id);
    try {
      const updated = await renameStudioGenerationTask(task, name);
      if (task.backendKind === "generation_batch")
        generationRequest.current += 1;
      updateData((current) =>
        applyTaskEdit(current, task, { title: updated.title }),
      );
      setRenamingId(null);
      changeName("");
      notify("视频名称已更新。");
    } catch (cause) {
      notify(
        cause instanceof Error && cause.message.trim()
          ? cause.message
          : "重命名失败，请重试。",
      );
    } finally {
      setRenameSavingId(null);
    }
  };
  return (
    <section className="studio-tasks-page">
      {/* 任务列表标题由页面入口提供。
          工具并轨一行（用户拍板 2026-11-15）：页签左、类型筛选与历史任务
          入口右，不再上下错位悬浮。 */}
      <div className="studio-filter-bar">
        {!worksOnly && (
          <Tabs
            value={status}
            onChange={setStatus}
            items={[
              { id: "all", label: "全部" },
              { id: "active", label: `进行中 ${activeCount}` },
              { id: "attention", label: `待处理 ${attentionCount}` },
              { id: "completed", label: "已完成" },
            ]}
          />
        )}
        {worksOnly ? (
          <Button onClick={() => navigate("tasks")}>查看全部任务</Button>
        ) : (
          <Button onClick={() => navigate("works")}>查看全部成片</Button>
        )}
        <div className="studio-task-toolbar-right">
          <FilterSelect
            label="类型"
            items={kindItems}
            value={kind}
            onChange={setKind}
          />
          {!review && (
            <Button onClick={() => openLive("tasks")}>历史任务与下载</Button>
          )}
        </div>
      </div>
      <p className="studio-result-count" role="status">
        {worksOnly
          ? `已加载 ${tasks.length} 条成片记录`
          : `共 ${tasks.length} 条任务`}
      </p>
      <div className="studio-table-wrap">
        <table className="studio-table">
          <thead>
            <tr>
              <th>作品</th>
              <th>类型</th>
              <th>状态</th>
              <th>提交时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {tasks.map((task) => (
              <TaskRow
                key={task.id}
                task={task}
                submitted={formatTaskTime(task.submitted)}
                freshness={taskFreshness(task)}
                userId={user.id}
                cancelling={cancellingId === task.id}
                removing={removingId === task.id}
                startRename={startRename}
                openTask={openTask}
                cancelTask={cancelTask}
                setPendingRemoveId={setPendingRemoveId}
                editor={
                  renamingId === task.id
                    ? {
                        draft: renameDraft.current,
                        change: changeName,
                        valid: canSaveName,
                        saving: renameSavingId === task.id,
                        save: () => saveTaskName(task),
                        close: () => setRenamingId(null),
                      }
                    : undefined
                }
              />
            ))}
          </tbody>
        </table>
        {!tasks.length && (
          <Empty
            title={data.loading ? "正在加载任务" : "当前筛选下暂无任务"}
            description="真实生成任务会在这里显示，不会因接口失败填入示例结果。"
            action={
              status !== "all" || kind !== "全部" ? (
                <Button
                  onClick={() => {
                    setStatus("all");
                    setKind("全部");
                  }}
                >
                  清除筛选
                </Button>
              ) : undefined
            }
          />
        )}
      </div>
      {!review && (generationPage || replicaPage || oralPage) ? (
        <fieldset className="studio-page-actions" aria-label="任务历史分页">
          <span>
            普通批次已加载 {generationCount}
            {generationPage ? ` / ${generationPage.total}` : ""}
          </span>
          <Button
            disabled={loadingHistory !== null || !generationPage?.nextCursor}
            onClick={() => void loadHistory("generation")}
          >
            {loadingHistory === "generation"
              ? "加载普通批次中…"
              : "加载更多普通批次"}
          </Button>
          <span>
            复刻任务已加载 {replicaCount}
            {replicaPage ? ` / ${replicaPage.total}` : ""}
          </span>
          <Button
            disabled={loadingHistory !== null || !replicaPage?.nextCursor}
            onClick={() => void loadHistory("replica")}
          >
            {loadingHistory === "replica"
              ? "加载复刻任务中…"
              : "加载更多复刻任务"}
          </Button>
          <span>
            口播任务已加载 {oralPage?.loaded ?? 0}
            {oralPage ? ` / ${oralPage.total}` : ""}
          </span>
          <Button
            disabled={
              loadingHistory !== null ||
              !oralPage ||
              oralPage.loaded >= oralPage.total
            }
            onClick={() => void loadHistory("oral")}
          >
            {loadingHistory === "oral" ? "加载口播任务中…" : "加载更多口播任务"}
          </Button>
        </fieldset>
      ) : null}
      {!review && (
        <Hint>
          普通批次与口播任务分别分页；状态待确认的任务请先核对，不要直接重复提交。
        </Hint>
      )}
      {pendingRemove ? (
        <StudioDialog
          title="从任务列表移除"
          onClose={() => setPendingRemoveId(undefined)}
        >
          <div className="studio-confirm-panel">
            <p>
              确定从任务列表移除「{pendingRemove.title}」吗？
              仅从本账号列表移除，不会取消正在进行的任务，也不影响已产生的费用与生成结果。
            </p>
            <div className="studio-confirm-actions">
              <Button
                variant="quiet"
                onClick={() => setPendingRemoveId(undefined)}
              >
                取消
              </Button>
              <Button
                variant="primary"
                disabled={removingId === pendingRemove.id}
                onClick={() => void removeTask(pendingRemove)}
              >
                {removingId === pendingRemove.id ? "移除中…" : "确认移除"}
              </Button>
            </div>
          </div>
        </StudioDialog>
      ) : null}
    </section>
  );
}

function ReplicaCandidateGallery({ task }: { task: StudioTask }) {
  const assetIds =
    task.firstFrame?.candidateAssetIds ?? EMPTY_REPLICA_ASSET_IDS;
  const previewAssetIds = useMemo(
    () =>
      task.sourceFrameAssetId
        ? [
            task.sourceFrameAssetId,
            ...assetIds.filter(
              (assetId) => assetId !== task.sourceFrameAssetId,
            ),
          ]
        : assetIds,
    [assetIds, task.sourceFrameAssetId],
  );
  const [urls, setUrls] = useState<Record<string, string>>({});
  useEffect(() => {
    let active = true;
    if (!previewAssetIds.length) {
      setUrls({});
      return;
    }
    void Promise.allSettled(
      previewAssetIds.map(async (assetId) => ({
        assetId,
        url: (await getAssetDownloadUrl(assetId)).url,
      })),
    ).then((results) => {
      if (!active) return;
      setUrls(
        Object.fromEntries(
          results.flatMap((result) =>
            result.status === "fulfilled"
              ? [[result.value.assetId, result.value.url]]
              : [],
          ),
        ),
      );
    });
    return () => {
      active = false;
    };
  }, [previewAssetIds]);
  if (!previewAssetIds.length) return null;
  return (
    <Panel>
      <h2>{task.sourceFrameAssetId ? "首帧对照" : "首帧候选"}</h2>
      <p>
        已生成 {task.firstFrame?.generatedCount ?? assetIds.length} 张，已检查{" "}
        {task.firstFrame?.checkedCount ?? 0} 张，通过{" "}
        {task.firstFrame?.passedCount ?? 0} 张。
      </p>
      <div className="studio-replica-candidates">
        {task.sourceFrameAssetId && (
          <div className="studio-replica-candidate-card">
            {urls[task.sourceFrameAssetId] ? (
              <img
                className="studio-replica-candidate"
                src={urls[task.sourceFrameAssetId]}
                alt="原片开场"
              />
            ) : (
              <span className="studio-replica-candidate">原片开场暂无预览</span>
            )}
            <small>原片开场</small>
          </div>
        )}
        {assetIds.map((assetId, index) => {
          const candidate = task.firstFrame?.candidates?.find(
            (item) => item.assetId === assetId,
          );
          return (
            <div className="studio-replica-candidate-card" key={assetId}>
              {urls[assetId] ? (
                <img
                  className="studio-replica-candidate"
                  src={urls[assetId]}
                  alt={`首帧候选 ${index + 1}`}
                />
              ) : (
                <span className="studio-replica-candidate">
                  候选 {index + 1} 暂无预览
                </span>
              )}
              {candidate?.issues?.length ? (
                <small className="studio-replica-candidate-issues">
                  {candidate.issues.join("、")}
                </small>
              ) : null}
            </div>
          );
        })}
      </div>
    </Panel>
  );
}

// 深链详情可能先于首屏列表到达。列表覆盖详情专属字段时，即使阶段没变也要补读。
function replicaDetailRevision(task?: StudioTask) {
  if (task?.backendKind !== "replica_pipeline") return undefined;
  return JSON.stringify([
    task.backendStatus,
    task.projectId,
    task.batchId,
    task.firstFrame?.checkedCount,
    task.submissionUncertain,
    Boolean(task.feeSummary),
    task.sourceAssetId,
    task.sourceFrameAssetId,
  ]);
}

// 链接只在当前详情组件内有效，避免写入共享素材、草稿或任务缓存。
// 原片请求不携带站点来源。只隔离播放器，页面其余请求保持原有策略。
function OralPreview({ url, onError }: { url: string; onError: () => void }) {
  const [host, setHost] = useState<HTMLElement | null>(null);
  return (
    <>
      {host &&
        createPortal(
          <>
            <style>{previewStyles}</style>
            <VideoPreview
              src={url}
              controls
              aria-label="口播原片"
              onError={onError}
            />
          </>,
          host,
        )}
      <iframe
        title="口播原片播放"
        className="studio-media studio-result-preview studio-oral-player"
        sandbox="allow-same-origin"
        allowFullScreen
        referrerPolicy="no-referrer"
        srcDoc='<!doctype html><meta name="referrer" content="no-referrer"><body style="margin:0"></body>'
        onLoad={({ currentTarget }) =>
          setHost(currentTarget.contentDocument?.body ?? null)
        }
      />
    </>
  );
}

function OralResultLink({ task }: { task: StudioTask }) {
  const { notify, refresh, user } = useStudio();
  const [url, setUrl] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const canPreview =
    user.role !== "auditor" && task.directOralResult && !task.retryAction;
  const requested = useRef(false);

  const getLink = useCallback(async () => {
    setLoading(true);
    setUrl("");
    setError("");
    try {
      if (task.retryAction) {
        await retryStudioTask(task);
        notify("已提交重新获取成片链接的请求。");
        refresh();
        return;
      }
      const result = await getOralResultLink(taskBackendId(task));
      if (
        !/^https:\/\/hfcdn\.lingverse\.co\/[^?\\#\s][^\\#\s]*$/i.test(
          result.url,
        )
      ) {
        setError("成片链接无效，请重新获取。");
        return;
      }
      setUrl(result.url);
    } catch (error) {
      setError(
        error instanceof Error && "status" in error && error.status === 409
          ? "成片链接暂不可用，请刷新任务状态后重试。"
          : "暂时无法获取成片链接，请稍后重试。",
      );
    } finally {
      setLoading(false);
    }
  }, [task, notify, refresh]);

  async function copyLink() {
    try {
      await navigator.clipboard.writeText(url);
      notify("已复制成片链接。");
    } catch {
      notify("复制失败，请检查剪贴板权限后重试。");
    }
  }

  useEffect(() => {
    // 详情按账号、角色和任务重新挂载。轮询和 StrictMode 重跑不重复查单。
    if (!canPreview || requested.current) return;
    requested.current = true;
    void getLink();
  }, [canPreview, getLink]);

  return (
    <>
      {canPreview &&
        (url && !error ? (
          <OralPreview
            url={url}
            onError={() => setError("原片播放失败，请重新获取链接或下载原片。")}
          />
        ) : (
          <Media
            className="studio-result-preview"
            alt={error ? "预览暂不可用" : "正在加载预览…"}
          />
        ))}
      <Panel className={canPreview ? "studio-oral-actions" : ""}>
        <h2>{canPreview ? "动作" : "口播成片"}</h2>
        {user.role === "auditor" ? (
          <Hint>当前账号仅可查看任务状态。</Hint>
        ) : (
          <>
            <div className="studio-result-actions">
              {url && (
                <>
                  <a
                    className="studio-button studio-button--outline"
                    href={url}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <Icon name="download" />
                    下载原片
                  </a>
                  <Button onClick={copyLink}>复制链接</Button>
                </>
              )}
              <Button disabled={loading} onClick={getLink}>
                {loading ? "获取中…" : "重新获取链接"}
              </Button>
            </div>
            {error && <Hint>{error}</Hint>}
            {url && <Hint>视频生成后，请尽快下载原片。</Hint>}
            {task.retryAction && !error && (
              <Hint>成片链接准备失败，请重新获取。</Hint>
            )}
          </>
        )}
      </Panel>
    </>
  );
}

export function TaskDetailPage() {
  const {
    state,
    data,
    navigate,
    openLive,
    openPicker,
    review,
    updateData,
    notify,
    user,
  } = useStudio();
  const [actionBusy, setActionBusy] = useState<"download" | "archive">();
  const [previewLoad, setPreviewLoad] = useState<{
    key?: string;
    asset?: StudioAsset;
    /** expired：直链交付的成片已失效（服务端 410），重试也无法恢复。 */
    status: "idle" | "loading" | "empty" | "error" | "ready" | "expired";
  }>({ status: "idle" });
  const [detailLoad, setDetailLoad] = useState<{
    key?: string;
    status: "idle" | "loading" | "error" | "ready";
    error?: string;
  }>({ status: "idle" });
  const [detailRetry, setDetailRetry] = useState(0);
  const previewRequestRef = useRef(0);
  const detailRequestRef = useRef(0);
  const detailUserIdRef = useRef(user.id);
  const verifiedDetailRef = useRef<
    { key: string; userId: string; replicaRevision?: string } | undefined
  >(undefined);
  detailUserIdRef.current = user.id;
  const selected = data.tasks.find((item) => item.id === state.selectedTaskId);
  const batch =
    !selected && state.selectedTaskKind === "generation_batch"
      ? findBatch(data.taskFacts, state.selectedTaskBackendId)
      : undefined;
  const task =
    selected ??
    (batch && studioTask({ ...batch, replica_pipeline_id: undefined }));
  const factsRef = useRef(data.taskFacts);
  factsRef.current = data.taskFacts;
  const replicaRevision = replicaDetailRevision(task);
  const currentResultIdRef = useRef(task?.resultId);
  currentResultIdRef.current = task?.resultId;
  const currentPreviewUrlRef = useRef<string | undefined>(undefined);
  const detailKind = state.selectedTaskKind;
  const detailId = state.selectedTaskBackendId;
  const detailKey =
    detailKind && detailId ? `${detailKind}:${detailId}` : undefined;
  const detailContextKey = detailKey ? `${user.id}:${detailKey}` : undefined;
  const taskMatchesRoute =
    task !== undefined &&
    task.backendKind === detailKind &&
    taskBackendId(task) === detailId;
  const taskIsVerified =
    review ||
    !detailContextKey ||
    (taskMatchesRoute &&
      verifiedDetailRef.current?.key === detailContextKey &&
      verifiedDetailRef.current?.userId === user.id);
  const previewContextKey = `${user.id}:${user.role}:${detailKey ?? state.selectedTaskId ?? "none"}:${task?.batchId ?? "none"}`;
  const previewContextRef = useRef(previewContextKey);
  previewContextRef.current = previewContextKey;
  useEffect(() => {
    previewContextRef.current = previewContextKey;
    setActionBusy(undefined);
    return () => {
      previewRequestRef.current += 1;
    };
  }, [previewContextKey]);
  useEffect(() => {
    void detailRetry;
    if (review || !detailKind || !detailId) return;
    if (
      taskMatchesRoute &&
      verifiedDetailRef.current?.key === detailContextKey &&
      verifiedDetailRef.current?.userId === user.id &&
      verifiedDetailRef.current?.replicaRevision === replicaRevision
    )
      return;
    const start = factsRef.current;
    const requestId = ++detailRequestRef.current;
    const requestedUserId = user.id;
    let active = true;
    setDetailLoad({ key: detailContextKey, status: "loading" });
    void loadStudioTaskDetail(detailKind, detailId)
      .then((loaded) => {
        if (
          !active ||
          requestId !== detailRequestRef.current ||
          detailUserIdRef.current !== requestedUserId
        )
          return;
        verifiedDetailRef.current = {
          key: detailContextKey as string,
          userId: requestedUserId,
          replicaRevision: replicaDetailRevision(detailTask(loaded)),
        };
        updateData((current) => updateTaskDetail(current, loaded, start));
        setDetailLoad({ key: detailContextKey, status: "ready" });
      })
      .catch((cause: unknown) => {
        if (
          !active ||
          requestId !== detailRequestRef.current ||
          detailUserIdRef.current !== requestedUserId
        )
          return;
        setDetailLoad({
          key: detailContextKey,
          status: "error",
          error: customerVisibleErrorMessage(
            cause,
            "任务详情暂不可用，请重试。",
          ),
        });
      });
    return () => {
      active = false;
      detailRequestRef.current += 1;
    };
  }, [
    detailId,
    detailContextKey,
    detailKind,
    detailRetry,
    replicaRevision,
    review,
    taskMatchesRoute,
    updateData,
    user.id,
  ]);
  const detailIsLoading =
    Boolean(detailContextKey && !taskIsVerified) &&
    !(detailLoad.key === detailContextKey && detailLoad.status === "error");
  const detailHasError =
    detailLoad.key === detailContextKey && detailLoad.status === "error";
  // Task-list polling contains persisted IDs only. Keep a loaded direct preview
  // in its user/task context so refreshing the list cannot unmount playback.
  const cachedPreview =
    previewLoad.key === previewContextKey ? previewLoad.asset : undefined;
  const result =
    (cachedPreview && (!task?.resultId || cachedPreview.id === task?.resultId)
      ? cachedPreview
      : undefined) ?? data.assets.find((asset) => asset.id === task?.resultId);
  currentPreviewUrlRef.current = result?.url;
  const previewStatus =
    previewLoad.key === previewContextKey ? previewLoad.status : "idle";
  const previewResult = useCallback(async () => {
    if (!task || !taskIsVerified || review || !taskHasDeliverable(task)) return;
    const requestedTask = task;
    const requestedContext = previewContextKey;
    const requestId = ++previewRequestRef.current;
    setPreviewLoad({ key: requestedContext, status: "loading" });
    try {
      const asset = await loadTaskPreview(requestedTask);
      if (
        requestId !== previewRequestRef.current ||
        previewContextRef.current !== requestedContext
      )
        return;
      if (!asset) {
        setPreviewLoad({ key: requestedContext, status: "empty" });
        return;
      }
      // A poll may have announced an archived/replaced asset while the old
      // signing request was in flight. Do not overwrite that physical ID.
      if (
        currentResultIdRef.current &&
        currentResultIdRef.current !== requestedTask.resultId &&
        currentResultIdRef.current !== asset.id
      ) {
        setPreviewLoad({ key: requestedContext, status: "idle" });
        return;
      }
      updateData((current) => withTaskResult(current, requestedTask, asset));
      setPreviewLoad({ key: requestedContext, status: "ready", asset });
    } catch (cause) {
      if (
        requestId === previewRequestRef.current &&
        previewContextRef.current === requestedContext
      )
        setPreviewLoad({
          key: requestedContext,
          status: isResultUrlExpired(cause) ? "expired" : "error",
        });
    }
  }, [task, taskIsVerified, review, previewContextKey, updateData]);
  // 部分完成 / 待核对的批次里已成功的成片同样可看、可存、可发布，
  // 不能只认「已完成」，否则已付费的成片在详情页不可见。
  const taskDeliverable = task ? taskHasDeliverable(task) : false;
  const oralLink = !review && (task?.directOralResult || task?.retryAction);
  // 轮到客户操作时把处理卡片直接嵌进详情：选首帧、确认分镜、确认费用都在这张
  // 卡片上完成。此前详情按钮跳到的是手动的复刻页，那里没有在途任务的处理入口
  // （评审 F06）。缺来源信息时退回到只带跳转按钮的入口。
  const replicaSource =
    task?.backendKind === "replica_pipeline" &&
    task.pendingAction &&
    !review &&
    !taskDeliverable
      ? taskReplicaSource(task)
      : undefined;
  const showFirstFrameComparisonFirst =
    !replicaSource &&
    task?.backendKind === "replica_pipeline" &&
    !taskDeliverable &&
    // 等客户选首帧时也把候选摆出来：详情页是消息中心与首页横幅的落点。
    (task.status === "failed" || task.pendingAction === "first_frame_choice") &&
    Boolean(
      task.sourceFrameAssetId || task.firstFrame?.candidateAssetIds?.length,
    );
  useEffect(() => {
    if (
      !review &&
      taskIsVerified &&
      taskDeliverable &&
      !oralLink &&
      !result?.url &&
      previewStatus === "idle"
    )
      void previewResult();
  }, [
    review,
    taskIsVerified,
    taskDeliverable,
    oralLink,
    result?.url,
    previewStatus,
    previewResult,
  ]);
  if (!task || !taskIsVerified || detailIsLoading || detailHasError)
    return (
      <Empty
        title={
          detailIsLoading
            ? "正在读取任务详情"
            : detailHasError
              ? "任务详情暂不可用"
              : "未选择任务"
        }
        description={
          detailLoad.key === detailContextKey ? detailLoad.error : undefined
        }
        action={
          detailHasError ? (
            <Button onClick={() => setDetailRetry((value) => value + 1)}>
              重试读取任务详情
            </Button>
          ) : (
            <Button onClick={() => navigate(state.returnTo ?? "tasks")}>
              返回任务中心
            </Button>
          )
        }
      />
    );
  const person = data.people.find((item) => item.id === task.ipId);
  const deliverySyncLabel = replicaDeliverySyncLabel(task);
  const failedBeforeBatch =
    task.backendKind === "replica_pipeline" &&
    task.status === "failed" &&
    !task.batchId;
  const hideRecreate =
    task.backendKind === "replica_pipeline" &&
    (task.submissionUncertain ||
      (failedBeforeBatch && !task.draftSnapshot) ||
      deliverySyncLabel ||
      (task.backendStatus === "NEEDS_REVIEW_SETTLED" &&
        task.canRegenerate === false));
  const openReplicaProject = (target: StudioTask) => {
    if (!target.projectId || !target.sourceAssetId) return;
    // 与爆款详情的同名入口同一写法：当前草稿已是这个项目就沿用，否则新建草稿。
    // 就地改当前草稿会把别的项目已改写的文案和首帧字段带进原项目。复刻页是手动
    // 工作台，没有在途任务的处理卡片——轮到客户操作的任务在详情里内嵌处理卡片，
    // 这里只在缺来源信息、卡片嵌不进来时作为兜底入口。
    const projectId = target.projectId;
    const sourceAssetId = target.sourceAssetId;
    navigate("replica", {
      draft:
        state.draft.projectId === projectId
          ? state.draft
          : {
              ...createDraft(),
              projectId,
              sourceId: sourceAssetId,
              sourceAssetId,
            },
    });
  };
  const info = [
    ["任务类型", task.type],
    [
      "信息来源",
      task.driverMode === "audio"
        ? "完整口播音频"
        : task.scriptVersion
          ? `终稿 V${task.scriptVersion}`
          : task.backendKind === "oral_task"
            ? "文案口播"
            : task.projectId
              ? "项目分镜"
              : "独立视频创作",
    ],
    ["IP", person?.name || "—"],
    ...(task.driverMode !== "audio"
      ? [
          [
            "声音",
            person?.voices.find((voice) => voice.id === task.voiceId)?.name ||
              "—",
          ],
        ]
      : []),
    [
      "口播分身",
      person?.avatars.find((avatar) => avatar.id === task.avatarId)?.name ||
        "—",
    ],
    ["提交时间", formatTaskTime(task.submitted)],
    // IA 改版第 5 项：成片不再归档进素材库（素材库已替换为平台培训内容）。
    [
      "资产状态",
      result?.saved
        ? "已保存"
        : previewStatus === "expired"
          ? "已过期"
          : result?.delivery === "direct"
            ? "临时成片"
            : "以任务返回结果为准",
    ],
  ];
  const creationPage =
    task.backendKind === "oral_task" || task.type === "数字人口播"
      ? "oral"
      : task.type === "人物置换"
        ? "replacement"
        : task.type === "视频生成"
          ? (task.draftSnapshot?.referenceIds.length ?? 0) > 0
            ? "reference"
            : "video"
          : "replica";
  const recreate = (
    page: "copy" | "oral" | "replica" | "video" | "reference" | "replacement",
    picker?: "reference" | "avatar" | "image" | "first-frame",
  ) => {
    const hasOralInputs =
      task.backendKind === "oral_task" &&
      (task.scriptText?.trim() ||
        (page === "oral" && task.driverMode === "audio"));
    if (!review && !task.draftSnapshot && !hasOralInputs) {
      openLive("tasks");
      notify(
        "请在原任务记录中使用重新生成，以保留服务端确认的镜头和素材参数。",
      );
      return;
    }
    navigate(page, { draft: draftFromTask(task), returnTo: "task-detail" });
    if (picker) openPicker(picker);
    if (!review) notify("已创建新的创作草稿，请核对正文与素材后重新确认。");
  };
  const archiveResult = async () => {
    const taskId = result?.generationTaskId;
    if (!result || !taskId || actionBusy || review || user.role === "auditor")
      return;
    const context = previewContextKey;
    const operation = ++previewRequestRef.current;
    const current = () =>
      previewContextRef.current === context &&
      previewRequestRef.current === operation;
    setActionBusy("archive");
    try {
      const archived = await archiveGenerationTask(taskId);
      if (!current()) return;
      const id = archived.result_asset_id;
      if (!id) throw new Error("成片仍在保存中，请稍后再试。");
      // 归档和预览签名是两个独立结果：签名失败不能抹掉已成功保存的资产。
      let preview: string | undefined;
      try {
        preview = await createGenerationResultPreviewUrl(id);
      } catch {
        if (current())
          notify("成片已保存，但预览链接获取失败；可以直接发布或重试预览。");
      }
      if (!current()) return;
      const asset: StudioAsset = {
        ...result,
        id,
        assetId: id,
        url: preview,
        delivery: undefined,
        saved: true,
      };
      updateData((current) => withTaskResult(current, task, asset, true));
      setPreviewLoad({
        key: context,
        status: preview ? "ready" : "error",
        asset,
      });
    } catch (cause) {
      if (!current()) return;
      if (isResultUrlExpired(cause)) {
        setPreviewLoad({ key: context, status: "expired", asset: result });
      } else
        notify(customerVisibleErrorMessage(cause, "保存成片失败，请重试。"));
    } finally {
      if (previewContextRef.current === context) setActionBusy(undefined);
    }
  };
  const downloadResult = async () => {
    if (review) {
      notify(
        "这是效果审核示例，未提供可下载成片；真实任务通过原有下载接口获取。",
      );
      return;
    }
    if (task.backendKind !== "oral_task") {
      openLive("tasks");
      return;
    }
    setActionBusy("download");
    try {
      await downloadStudioTaskResult(task);
    } catch (error) {
      notify(
        error instanceof Error && error.message.trim()
          ? error.message.trim()
          : "口播成片下载失败，请重试。",
      );
    } finally {
      setActionBusy(undefined);
    }
  };
  return (
    <section className="studio-task-detail">
      <div className="studio-task-heading">
        <h1>任务详情与结果</h1>
        <Button onClick={() => navigate(state.returnTo ?? "tasks")}>
          <Icon name="back" />
          返回任务中心
        </Button>
      </div>
      <header>
        <h2>{task.title}</h2>
        <span className="studio-tag">{task.type}</span>
        <Status task={task} />
      </header>
      {task.failure && !deliverySyncLabel && (
        <p className="studio-task-failure" role="alert">
          {task.failure.message}
        </p>
      )}
      {failedBeforeBatch && (
        <Hint>
          原任务已停止，不会自动重试或新增扣费。
          {task.projectId ? "打开原项目可查看已有成果。" : "原项目暂不可用。"}
        </Hint>
      )}
      <p>
        {task.submissionUncertain
          ? `${task.progressLabel}。已保留原任务，核对期间无需重复提交。`
          : task.pendingAction
            ? pendingActionHint(task)
            : task.status === "partial"
              ? `本批已有 ${task.deliverableCount ?? 0} 条成片可查看，其余未生成成功，失败部分暂扣的积分会自动退回。`
              : task.status === "uncertain" &&
                  taskDeliverable &&
                  !deliverySyncLabel
                ? "已生成的成片可正常查看；其余任务的提交结果待核对，暂扣的积分会在核对后结算或退回。"
                : taskDeliverable
                  ? "作品已生成完成，可查看与管理生成结果"
                  : "任务状态实时以服务端记录为准"}
      </p>
      <div className="studio-result-grid">
        {oralLink ? (
          <OralResultLink key={previewContextKey} task={task} />
        ) : showFirstFrameComparisonFirst ? (
          <ReplicaCandidateGallery task={task} />
        ) : replicaSource ? (
          <AdaptiveReplicaControl
            key={`${user.id}:${task.id}`}
            video={replicaSource.video}
            uploadedSource={replicaSource.uploadedSource}
            presentation="detail"
            embedded
          />
        ) : (
          <Media
            asset={
              (taskDeliverable && result) ||
              (taskDeliverable && task.poster
                ? {
                    id: task.id,
                    name: task.title,
                    kind: "video",
                    poster: task.poster,
                    group: "任务",
                    source: "任务中心",
                    saved: false,
                  }
                : undefined)
            }
            alt={
              taskDeliverable
                ? task.title
                : "任务处理中或待核对，尚无可预览成片"
            }
            className="studio-result-preview"
            onError={(failedUrl) => {
              if (
                !failedUrl ||
                previewContextRef.current !== previewContextKey ||
                currentPreviewUrlRef.current !== failedUrl
              )
                return;
              setPreviewLoad({
                key: previewContextKey,
                status: "error",
                asset: result,
              });
              // 直链交付的成片播放失败时复查一次直链：已失效就明确告诉用户，
              // 而不是一直提示「预览加载失败，请重试」。
              const directTaskId =
                result && !result.saved ? result.generationTaskId : undefined;
              if (!directTaskId || review) return;
              const requestedContext = previewContextKey;
              void createGenerationTaskPreviewUrl(directTaskId, {
                verify: true,
              }).catch((cause: unknown) => {
                if (
                  isResultUrlExpired(cause) &&
                  previewContextRef.current === requestedContext
                )
                  setPreviewLoad({
                    key: requestedContext,
                    status: "expired",
                    asset: result,
                  });
              });
            }}
          />
        )}
        <Panel>
          <h2>任务信息</h2>
          <dl className="studio-details">
            {info.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        </Panel>
        {task.feeSummary && (
          <Panel>
            <h2>费用汇总</h2>
            <dl className="studio-details">
              <div>
                <dt>拆解与首帧已结算</dt>
                <dd>{task.feeSummary.settledCredits} 积分</dd>
              </div>
              <div>
                <dt>拆解与首帧当前预占</dt>
                <dd>{task.feeSummary.reservedCredits} 积分</dd>
              </div>
            </dl>
            <Hint>
              仅汇总视频拆解与人物首帧处理费用；成片生成费用按生成批次另行结算。
            </Hint>
          </Panel>
        )}
        {!showFirstFrameComparisonFirst && !replicaSource && (
          <ReplicaCandidateGallery task={task} />
        )}
        {!oralLink && (
          <Panel>
            <h2>动作</h2>
            <div className="studio-result-actions">
              {!review &&
                taskDeliverable &&
                previewStatus !== "expired" &&
                (!result?.url || previewStatus === "error") && (
                  <Button
                    variant="primary"
                    onClick={previewResult}
                    disabled={previewStatus === "loading"}
                  >
                    <Icon name="play" />
                    {previewStatus === "loading"
                      ? "正在加载预览…"
                      : previewStatus === "error"
                        ? "重试预览"
                        : previewStatus === "empty"
                          ? "重新尝试"
                          : "预览成片"}
                  </Button>
                )}
              <Button
                onClick={() => void downloadResult()}
                disabled={!taskDeliverable || actionBusy === "download"}
              >
                <Icon name="download" />
                {actionBusy === "download" ? "正在下载…" : "下载成片"}
              </Button>
              {!review &&
                user.role !== "auditor" &&
                result?.delivery === "direct" &&
                previewStatus !== "expired" && (
                  <Button
                    disabled={Boolean(actionBusy)}
                    onClick={() => void archiveResult()}
                  >
                    {actionBusy === "archive" ? "保存中…" : "保存成片"}
                  </Button>
                )}
              <Button
                variant="primary"
                disabled={
                  !result?.saved || !taskDeliverable || user.role === "auditor"
                }
                onClick={() =>
                  navigate("publishing", { selectedAssetId: result?.id })
                }
              >
                <Icon name="upload" />
                去发布管理
              </Button>
            </div>
            {previewStatus === "empty" && (
              <Hint>该批次暂时没有可预览的成功结果。</Hint>
            )}
            {previewStatus === "error" && <Hint>预览加载失败，请重试。</Hint>}
            {previewStatus === "expired" && (
              <Hint>{RESULT_URL_EXPIRED_MESSAGE}</Hint>
            )}
            {result && !result.saved && previewStatus !== "expired" && (
              <Hint>
                {DIRECT_RESULT_RETENTION_HINT}
                请在有效期内下载留存，或保存成片后前往发布。
              </Hint>
            )}
            {!review && taskDeliverable && (
              <Hint>
                预览仅展示首个可用结果；完整结果与下载请进入“历史任务与下载”。
              </Hint>
            )}
            <Hint>进入发布管理仅创建发布草稿，不会自动发布。</Hint>
            {task.status === "uncertain" &&
              !task.pendingAction &&
              !task.retryAction &&
              !deliverySyncLabel && (
                <Button
                  onClick={() => {
                    if (
                      task.submissionUncertain &&
                      !task.batchId &&
                      detailContextKey
                    ) {
                      verifiedDetailRef.current = undefined;
                      setDetailRetry((value) => value + 1);
                    } else openLive("tasks");
                  }}
                >
                  核对任务状态
                </Button>
              )}
            {/* 处理卡片已经嵌在详情里时不再给跳转按钮：同一件事只留一个入口。 */}
            {!replicaSource &&
              task.pendingAction &&
              task.backendKind === "replica_pipeline" &&
              task.projectId &&
              task.sourceAssetId && (
                <Button
                  variant="primary"
                  onClick={() => openReplicaProject(task)}
                >
                  {pendingActionButton(task)}
                </Button>
              )}
            {task.status === "failed" &&
              task.backendKind === "replica_pipeline" &&
              task.projectId &&
              task.sourceAssetId && (
                <Button onClick={() => openReplicaProject(task)}>
                  打开原项目继续
                </Button>
              )}
          </Panel>
        )}
        {!hideRecreate && (
          <Panel>
            <h2>基于此任务再创作</h2>
            <div className="studio-recreate">
              <Button
                onClick={() => recreate("copy")}
                disabled={
                  !review &&
                  task.backendKind === "oral_task" &&
                  !task.scriptText?.trim() &&
                  !task.draftSnapshot?.script.text.trim()
                }
              >
                <Icon name="pen" />
                调整脚本
              </Button>
              <Button
                disabled={user.role === "auditor"}
                onClick={() => {
                  if (task.backendKind === "oral_task")
                    recreate("oral", "avatar");
                  else if (task.type === "人物置换")
                    recreate("replacement", "image");
                  else if (task.type === "视频生成") {
                    const hasReferences =
                      (task.draftSnapshot?.referenceIds.length ?? 0) > 0;
                    recreate(
                      hasReferences ? "reference" : "video",
                      hasReferences ? "reference" : "first-frame",
                    );
                  } else recreate("replica", "first-frame");
                }}
              >
                <Icon name="image" />
                更换素材
              </Button>
              <Button onClick={() => recreate(creationPage)}>
                <Icon name="refresh" />
                新建草稿
              </Button>
            </div>
          </Panel>
        )}
      </div>
    </section>
  );
}

export type StudioAccountSummary = {
  walletStatus: "loading" | "ready" | "error" | "unknown";
  availableCredits: number | null;
  retryWallet: () => void;
  retryProfile?: () => void;
  profile: CustomerProfile | null;
  profileLoadError: string;
};

export function ProfilePage({
  accountSummary,
}: {
  accountSummary?: StudioAccountSummary;
}) {
  const { user, review, openLive, notify } = useStudio();
  const [name, setName] = useState(user.display_name || user.username);
  const [profileTab, setProfileTab] = useState("overview");
  // C10b 通知偏好：进页拉取，乐观保存、失败回退；审核模式只演示不落库。
  const [notificationsEnabled, setNotificationsEnabled] = useState<
    boolean | null
  >(null);
  const [savingNotifications, setSavingNotifications] = useState(false);

  useEffect(() => {
    setName(user.display_name || user.username);
  }, [user.display_name, user.username]);

  useEffect(() => {
    if (review) {
      setNotificationsEnabled(true);
      return;
    }
    let cancelled = false;
    getStudioNotificationPreferences()
      .then((prefs) => {
        if (!cancelled) setNotificationsEnabled(prefs.enabled);
      })
      .catch(() => {
        if (!cancelled) setNotificationsEnabled(null);
      });
    return () => {
      cancelled = true;
    };
  }, [review]);

  async function toggleNotifications() {
    if (review) {
      notify("审核模式下为演示开关，不保存设置。");
      return;
    }
    if (notificationsEnabled === null || savingNotifications) return;
    const previous = notificationsEnabled;
    const next = !previous;
    setNotificationsEnabled(next);
    setSavingNotifications(true);
    try {
      await updateStudioNotificationPreferences(next);
      notify(next ? "已开启通知。" : "已关闭通知。");
    } catch (cause) {
      setNotificationsEnabled(previous);
      notify(cause instanceof Error ? cause.message : "保存通知偏好失败");
    } finally {
      setSavingNotifications(false);
    }
  }
  return (
    <section className="studio-profile">
      <h1>用户档案</h1>
      <div className="studio-profile-identity">
        {review ? (
          <img src="/studio/li.png" alt="登录账户" />
        ) : (
          <span className="studio-user-initial">
            {user.display_name?.slice(0, 1) || "我"}
          </span>
        )}
        <div>
          <h2>
            {user.display_name || user.username}
            <span className="studio-tag">登录账户</span>
          </h2>
          <p>{review ? "众墅之家" : "账户资料"}</p>
          <small>与创作用的人物 IP 分开管理</small>
        </div>
      </div>
      <Tabs
        value={profileTab}
        onChange={(id) =>
          id === "billing"
            ? openLive("wallet")
            : id === "devices"
              ? openLive("profile")
              : setProfileTab(id)
        }
        items={[
          { id: "overview", label: "账户资料" },
          { id: "publishing", label: "发布账号" },
          { id: "billing", label: "使用记录" },
          { id: "devices", label: "设备管理" },
        ]}
      />
      {profileTab === "publishing" ? (
        <PublishAccountsPanel notify={notify} />
      ) : (
        <>
          <div className="studio-profile-grid">
            <Panel>
              <h2>账户资料</h2>
              <Field label="用户名">
                <input
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  readOnly={!review}
                />
              </Field>
              <dl className="studio-details">
                <div>
                  <dt>账号</dt>
                  <dd>{accountSummary?.profile?.username ?? user.username}</dd>
                </div>
                <div>
                  <dt>加入时间</dt>
                  <dd>
                    {accountSummary?.profile?.joined_at
                      ? new Date(
                          accountSummary.profile.joined_at,
                        ).toLocaleDateString("zh-CN")
                      : review
                        ? "审核示例"
                        : "未查询"}
                  </dd>
                </div>
                <div>
                  <dt>
                    通知偏好<small>接收任务完成及异常状态通知</small>
                  </dt>
                  <dd>
                    <button
                      type="button"
                      className="studio-switch"
                      aria-label="通知偏好"
                      aria-pressed={notificationsEnabled === true}
                      disabled={
                        notificationsEnabled === null || savingNotifications
                      }
                      onClick={() => void toggleNotifications()}
                    >
                      {notificationsEnabled === false
                        ? "关闭"
                        : notificationsEnabled === null
                          ? "—"
                          : "开启"}
                    </button>
                  </dd>
                </div>
              </dl>
            </Panel>
            <Panel>
              <h2>发布账号概览</h2>
              <p>扫码账号与登录状态保存在本机。</p>
              <Button onClick={() => setProfileTab("publishing")}>
                <Icon name="person" />
                管理发布账号
              </Button>
            </Panel>
            <Panel>
              <h2>账户使用概览</h2>
              <dl className="studio-details">
                <div>
                  <dt>账户余额</dt>
                  <dd>
                    {accountSummary?.walletStatus === "ready" &&
                    accountSummary.availableCredits !== null
                      ? `${accountSummary.availableCredits} 积分`
                      : accountSummary?.walletStatus === "loading"
                        ? "查询中"
                        : accountSummary?.walletStatus === "error"
                          ? "读取失败"
                          : "未查询"}
                  </dd>
                </div>
                {accountSummary?.walletStatus === "error" && (
                  <div>
                    <dt>余额查询</dt>
                    <dd>
                      <Button onClick={accountSummary.retryWallet}>
                        重试余额查询
                      </Button>
                    </dd>
                  </div>
                )}
                {accountSummary?.profileLoadError && (
                  <div>
                    <dt>资料状态</dt>
                    <dd>
                      {accountSummary.profileLoadError}
                      {accountSummary.retryProfile && (
                        <Button onClick={accountSummary.retryProfile}>
                          重试资料查询
                        </Button>
                      )}
                    </dd>
                  </div>
                )}
                <div>
                  <dt>
                    使用记录<small>查看详细的使用记录</small>
                  </dt>
                  <dd>
                    <Button onClick={() => openLive("wallet")}>
                      查看使用记录
                    </Button>
                  </dd>
                </div>
              </dl>
            </Panel>
            <Panel>
              <h2>设备摘要</h2>
              <div className="studio-device-summary">
                <span>
                  {review
                    ? "多台设备可同时在线"
                    : "进入设备管理查看当前绑定记录"}
                </span>
                <Button onClick={() => openLive("profile")}>管理设备</Button>
              </div>
            </Panel>
          </div>
          <div className="studio-profile-save">
            <Button
              variant="primary"
              onClick={() =>
                review
                  ? notify("示例账户，不保存真实资料。")
                  : openLive("profile")
              }
            >
              {review ? "保存资料" : "编辑账户资料"}
            </Button>
          </div>
        </>
      )}
    </section>
  );
}

export { PublishAccountsPanel };
