import { useCallback, useEffect, useRef, useState } from "react";
import {
  type AnalysisVersion,
  type CharacterReferenceSelection,
  confirmFirstFrame,
  type FirstFrameCandidate,
  type FirstFrameModel,
  type FirstFrameReuse,
  type FirstFrameTask,
  type GenerateFirstFramesInput,
  generateFirstFrames,
  getAssetDownloadUrl,
  getLatestFirstFrameTask,
  getLatestProjectFirstFrameSelection,
  getLatestProjectFirstFrames,
  getProjectFirstFrameHistory,
  getWorkspacePricing,
  readFirstFrameCandidates,
  readFirstFrameSelectionPayload,
  resumeFirstFrameGeneration,
} from "./api";
import { VideoPreview } from "./VideoPreview";

const DEFAULT_PROMPT =
  "保留原图的镜头位置、人物姿态、动作、场景、构图、道具、光线与色调，只将原人物身份替换为角色库人物；保持自然皮肤、正确肢体和真实透视；不得增加或删除主体。";

const SOURCE_FRAME_SELECTION_STALE_MESSAGE =
  "源画面候选已更新，请先重新确认源画面，再生成候选首帧。";

type PendingFirstFrameGeneration = {
  promise: Promise<AnalysisVersion>;
  startedAt: number;
};

export function FirstFrameSelection({
  analysisVersionId,
  currentShotCardVersionId,
  banded = false,
  legacyCharacterSelected = false,
  onBusyChange,
  onSelectionChange,
  onSourceFrameRefresh,
  projectId,
  readOnly = false,
  referenceSelection,
  shotCardVersionId,
  generationBlockedReason,
  simplified = false,
  sourceFrameSelectionId,
}: {
  /** 三带布局（控制带 / 媒体带 / 操作带）：供复刻页第 2 节与左栏媒体框对齐。 */
  banded?: boolean;
  // 复用核对的是本次拆解及其完整分镜，生成时的开场修订仍单独传入。
  analysisVersionId?: string;
  currentShotCardVersionId?: string;
  legacyCharacterSelected?: boolean;
  onBusyChange?: (isBusy: boolean) => void;
  onSelectionChange?: (selection: AnalysisVersion | null) => void;
  onSourceFrameRefresh?: () => void;
  projectId: string;
  readOnly?: boolean;
  referenceSelection: CharacterReferenceSelection | null;
  shotCardVersionId?: string;
  generationBlockedReason?: string;
  // 详情页简化模式：模型固定 gpt-image-2（Nano 仅保留为后端备选）、
  // 隐藏编辑提示词，生成参数全部走内置默认值。
  simplified?: boolean;
  sourceFrameSelectionId: string | null;
}) {
  const [version, setVersion] = useState<AnalysisVersion | null>(null);
  // 数据库里版本号最大的候选版本：输入过期时 latest 端点为 null，前端以历史
  // 列表首项为准，用于区分“浏览历史版本”与“浏览最新版本”。
  const [latestVersionId, setLatestVersionId] = useState("");
  // 只允许服务端明确标为可复用的过期候选重新确认。查看历史不改变当前绑定。
  const [reuse, setReuse] = useState<FirstFrameReuse>();
  const [candidatesStale, setCandidatesStale] = useState(false);
  const [history, setHistory] = useState<AnalysisVersion[]>([]);
  const [previewUrls, setPreviewUrls] = useState<Record<string, string>>({});
  const [selectedAssetId, setSelectedAssetId] = useState("");
  const [model, setModel] = useState<FirstFrameModel>("gpt-image-2");
  const [prompt, setPrompt] = useState(DEFAULT_PROMPT);
  const quantity = 1;
  const [batchCredits, setBatchCredits] = useState<number | null>(null);
  const [pricingError, setPricingError] = useState("");
  useEffect(() => {
    let active = true;
    if (!readOnly) {
      void getWorkspacePricing()
        .then((pricing) => {
          const price = pricing.prices.find(
            (item) => item.subject === "first_frame",
          );
          if (active && price) setBatchCredits(price.unit_credits * quantity);
          else if (active) setPricingError("首帧报价暂不可用，请刷新后重试。");
        })
        .catch(() => {
          if (active) setPricingError("首帧报价暂不可用，请刷新后重试。");
        });
    }
    return () => {
      active = false;
    };
  }, [readOnly]);
  const [replaceScene, setReplaceScene] = useState(false);
  const [aspectRatio, setAspectRatio] = useState<
    NonNullable<GenerateFirstFramesInput["aspect_ratio"]> | "source"
  >("source");
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [isLoading, setIsLoading] = useState(true);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [generationStartedAt, setGenerationStartedAt] = useState<number | null>(
    null,
  );
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [generationTask, setGenerationTask] = useState<FirstFrameTask | null>(
    null,
  );
  const [taskReadAttempt, setTaskReadAttempt] = useState(0);
  const [taskRead, setTaskRead] = useState<{ key: string; failed: boolean }>();
  const [candidateReadFailed, setCandidateReadFailed] = useState(false);
  const loadRequestId = useRef(0);
  const currentCandidateVersionId = useRef<string | null | undefined>(null);
  const previewRetryCounts = useRef(new Map<string, number>());
  const generationWatchId = useRef(0);
  const confirmationLifecycleId = useRef(0);
  const onBusyChangeRef = useRef(onBusyChange);
  onBusyChangeRef.current = onBusyChange;
  const onSourceFrameRefreshRef = useRef(onSourceFrameRefresh);
  onSourceFrameRefreshRef.current = onSourceFrameRefresh;
  const referenceSelectionId = referenceSelection?.id ?? "";
  const characterVersionId = referenceSelection?.character_version_id;
  const inputContext = [
    projectId,
    analysisVersionId ?? "",
    currentShotCardVersionId ?? "",
    sourceFrameSelectionId ?? "",
    referenceSelectionId,
    characterVersionId ?? "",
    legacyCharacterSelected ? "legacy" : "versioned",
  ].join("\0");
  const [loadedInputContext, setLoadedInputContext] = useState(inputContext);
  const [versionInputContext, setVersionInputContext] = useState(inputContext);
  const confirmationInputContextRef = useRef(inputContext);
  const contextLoading = isLoading || loadedInputContext !== inputContext;
  const materialReady = versionInputContext === inputContext;
  const confirmationBindingKey = [
    inputContext,
    version?.id ?? "",
    selectedAssetId,
    aspectRatio,
    String(replaceScene),
  ].join("\0");
  const confirmationBindingKeyRef = useRef(confirmationBindingKey);
  confirmationBindingKeyRef.current = confirmationBindingKey;
  const taskStatus =
    generationTask?.project_id === projectId
      ? generationTask.status
      : undefined;
  const taskActive = taskStatus === "PENDING" || taskStatus === "RUNNING";
  const submissionUncertain = taskStatus === "SUBMISSION_UNCERTAIN";
  // 预览可能早于在途任务查询返回。先核实原任务，再放开新一笔生成。
  const taskReadKey = `${inputContext}\0${taskReadAttempt}`;
  const canGenerate =
    !generationBlockedReason &&
    taskRead?.key === taskReadKey &&
    !taskRead.failed &&
    !candidateReadFailed &&
    !taskActive &&
    !submissionUncertain &&
    Boolean(sourceFrameSelectionId) &&
    Boolean(referenceSelection || legacyCharacterSelected);

  const load = useCallback(
    async (
      preferredVersion?: AnalysisVersion,
      // P0-03-04：仅生成完成后的重载自动预选第一张候选（确认压缩为一次
      // 点击）；进入页面/切历史版本仍保持人工选择，stale 语义不变。
      autoSelectFirstCandidate = false,
    ) => {
      const requestId = loadRequestId.current + 1;
      loadRequestId.current = requestId;
      const isCurrentRequest = () => requestId === loadRequestId.current;
      setIsLoading(true);
      setError("");
      try {
        const [latestState, selection, versions] = await Promise.all([
          getLatestProjectFirstFrames(projectId),
          getLatestProjectFirstFrameSelection(projectId),
          getProjectFirstFrameHistory(projectId),
        ]);
        if (!isCurrentRequest()) {
          return;
        }
        setVersionInputContext(inputContext);
        setCandidateReadFailed(false);
        const latest = latestState.version;
        // 历史列表按版本号倒序，首项即数据库里最新的候选版本；latest 端点在
        // 输入过期时返回 null，此时仍以历史首项判定“最新版本”。
        const newestCandidatesVersionId = versions[0]?.id ?? latest?.id ?? "";
        // 上游已变更时允许重新生成。未过期却没读到已完成的候选，需先补读。
        currentCandidateVersionId.current = latestState.stale
          ? undefined
          : (latest?.id ?? null);
        const confirmedSelection = selection.version
          ? readFirstFrameSelectionPayload(selection.version)
          : null;
        const confirmedAssetId = confirmedSelection?.first_frame_asset_id;
        const confirmedCandidatesVersionId =
          confirmedSelection?.first_frame_candidates_version_id;
        // 首次使用 409 中的复用信息。确认后 latest 恢复正常，改选同批图片
        // 仍要从已确认记录带回版本，不能用普通确认覆盖复用关系。
        const offeredReuse = latestState.stale
          ? latestState.reuse
          : confirmedCandidatesVersionId === latest?.id
            ? confirmedSelection?.reuse
            : undefined;
        const latestInputs = versions[0]?.payload;
        if (
          offeredReuse &&
          (offeredReuse.analysis_version_id !== analysisVersionId ||
            offeredReuse.shot_card_version_id !== currentShotCardVersionId ||
            offeredReuse.candidates_version_id !== versions[0]?.id ||
            versions[0].project_id !== projectId ||
            latestInputs.source_frame_selection_version_id !==
              sourceFrameSelectionId ||
            (referenceSelectionId &&
              (latestInputs.character_reference_selection_id !==
                referenceSelectionId ||
                latestInputs.character_version_id !== characterVersionId)) ||
            (latest && latest.id !== offeredReuse.candidates_version_id))
        ) {
          setReuse(undefined);
          setVersion(null);
          setSelectedAssetId("");
          throw new Error("分镜或首帧候选已变化，请重新读取项目。");
        }
        const displayVersion =
          preferredVersion ?? latest ?? (offeredReuse ? versions[0] : null);
        const displayedReuse =
          offeredReuse &&
          displayVersion?.id === offeredReuse.candidates_version_id
            ? offeredReuse
            : undefined;
        setReuse(displayedReuse);
        // 问题3（历史版本全面放开+警示）：确认可能指向历史候选版本（用户
        // 显式选了旧版本里已付费的图）。在历史列表里按 id 定位该版本做候选
        // 校验，而不是强求等于最新版本；版本超出最近历史窗口时不再深校验，
        // 由后端生成门禁兜底。
        const confirmedCandidatesVersion =
          typeof confirmedCandidatesVersionId === "string"
            ? (versions.find(
                (item) => item.id === confirmedCandidatesVersionId,
              ) ??
              (latest?.id === confirmedCandidatesVersionId ? latest : null))
            : null;
        const confirmedCandidatesPayload = confirmedCandidatesVersion
          ? readFirstFrameCandidates(confirmedCandidatesVersion)
          : null;
        // 可以预览旧图不代表已按新分镜确认，不能提前解锁后续合成。
        // 复用确认只针对最新候选。后续出了新图，旧复用记录不能作为历史确认继续使用。
        const confirmationSuperseded = confirmedSelection?.reuse
          ? latestState.stale ||
            !offeredReuse ||
            (!referenceSelectionId && !legacyCharacterSelected)
          : latestState.stale &&
            (Boolean(offeredReuse) ||
              confirmedCandidatesVersionId === newestCandidatesVersionId);
        const currentSelection =
          !selection.stale &&
          typeof confirmedAssetId === "string" &&
          typeof confirmedCandidatesVersionId === "string" &&
          (confirmedCandidatesPayload === null ||
            confirmedCandidatesPayload.candidates.some(
              (candidate) => candidate.asset_id === confirmedAssetId,
            )) &&
          !confirmationSuperseded
            ? selection.version
            : null;
        onSelectionChange?.(currentSelection);
        setLatestVersionId(newestCandidatesVersionId);
        setCandidatesStale(latestState.stale || selection.stale);
        setHistory(versions);
        setVersion(displayVersion);
        setPreviewUrls({});
        previewRetryCounts.current.clear();
        // 换版本后，未完成的两段式覆盖确认必须重新开始。
        if (!displayVersion) {
          setSelectedAssetId("");
          setStatus(
            latestState.stale || selection.stale
              ? "上游输入已更新，请重新生成首帧。"
              : !sourceFrameSelectionId
                ? "请先确认当前源画面；首帧历史仍可查看。"
                : referenceSelectionId
                  ? "人物参考图已确认，可以生成首帧。"
                  : legacyCharacterSelected
                    ? "历史兼容人物已恢复，可以继续生成首帧。"
                    : "请先确认人物参考图；首帧历史仍可查看。",
          );
          return;
        }
        const payload = readFirstFrameCandidates(displayVersion);
        if (!payload) {
          setSelectedAssetId("");
          setCandidateReadFailed(true);
          setError("首帧候选数据暂不可用，请重新读取。");
          return;
        }
        setModel(payload.model);
        setAspectRatio(payload.aspect_ratio ?? "source");
        setReplaceScene(Boolean(payload.replace_scene));
        if (!simplified) {
          setPrompt(payload.prompt);
        }
        // P0-03-04：预选仅是建议，确认仍为人工动作；候选生成的付费语义
        // 不变（仍由用户显式点击触发）。
        // 三带布局把候选列表收进折叠区，必须默认预选最新候选，确认按钮才有对象。
        // 问题3：“最新候选已确认”只看指向最新版本的确认；指向历史版本的
        // 确认仍有效，但重新生成后依然预选最新候选，便于重新确认。
        const newestConfirmationIsCurrent =
          currentSelection !== null &&
          confirmedCandidatesVersionId === newestCandidatesVersionId;
        const latestCandidate = payload.candidates.at(-1);
        const canAutoSelect =
          (autoSelectFirstCandidate || banded) &&
          latestCandidate?.quality?.passed !== false &&
          !(latestState.stale || selection.stale) &&
          displayVersion.id === latest?.id &&
          !newestConfirmationIsCurrent;
        const canPreserveSelection =
          !(latestState.stale || selection.stale) &&
          displayVersion.id === latest?.id;
        setSelectedAssetId((currentAssetId) => {
          if (canAutoSelect) {
            // 单张流：最新生成的候选排在最后，默认预选它供用户查看确认。
            return latestCandidate?.asset_id ?? "";
          }
          return canPreserveSelection &&
            payload.candidates.some(
              (candidate) => candidate.asset_id === currentAssetId,
            )
            ? currentAssetId
            : "";
        });
        if (displayVersion.id !== newestCandidatesVersionId) {
          // 问题3：历史版本放开为可选、可确认；确认时给出“基于旧输入生成”警示。
          setStatus("正在查看历史版本（基于旧输入），可选中后确认。");
        } else if (displayedReuse && latestState.stale) {
          const previous =
            confirmedCandidatesVersionId === displayVersion.id
              ? payload.candidates.find(
                  (candidate) => candidate.asset_id === confirmedAssetId,
                )
              : undefined;
          setSelectedAssetId(
            previous?.asset_id ??
              (latestCandidate?.quality?.passed === false
                ? ""
                : (latestCandidate?.asset_id ?? "")),
          );
          setStatus(
            "视频已重新拆解。请核对首帧中的人物、场景和动作是否符合新分镜，确认复用不扣积分。",
          );
        } else if (latestState.stale || selection.stale) {
          setStatus("上游输入已更新，请重新生成首帧。");
        } else if (currentSelection !== null) {
          if (confirmedCandidatesVersionId === newestCandidatesVersionId) {
            if (typeof confirmedAssetId === "string") {
              setSelectedAssetId(confirmedAssetId);
            }
            setStatus("当前候选首帧已确认，将用于后续视频生成。");
          } else {
            setStatus("已确认历史版本首帧（基于旧输入），仍可用于生成。");
          }
        } else if (selection.version) {
          setStatus("已确认首帧与当前候选不一致，请重新确认。");
        } else if (canAutoSelect) {
          setStatus("已自动预选最新候选，请查看后确认。");
        } else {
          setStatus("");
        }
        const previews = await Promise.allSettled(
          [
            ...new Set([
              ...payload.candidates.map((candidate) => candidate.asset_id),
              ...(payload.review_mode === "HUMAN_CONFIRMATION"
                ? [
                    payload.source_frame_asset_id,
                    ...(payload.character_reference_asset_ids ?? []),
                  ].filter((id): id is string => Boolean(id))
                : []),
            ]),
          ].map(async (assetId) => {
            const download = await getAssetDownloadUrl(assetId);
            return [assetId, download.url] as const;
          }),
        );
        if (!isCurrentRequest()) {
          return;
        }
        setPreviewUrls(
          Object.fromEntries(
            previews.flatMap((result) =>
              result.status === "fulfilled" ? [result.value] : [],
            ),
          ),
        );
      } catch (requestError) {
        if (isCurrentRequest()) {
          onSelectionChange?.(null);
          setCandidateReadFailed(true);
          setStatus("");
          setError(
            requestError instanceof Error
              ? requestError.message
              : "读取人物置换首帧失败。",
          );
        }
      } finally {
        if (isCurrentRequest()) {
          setLoadedInputContext(inputContext);
          setIsLoading(false);
        }
      }
    },
    [
      analysisVersionId,
      characterVersionId,
      currentShotCardVersionId,
      legacyCharacterSelected,
      inputContext,
      onSelectionChange,
      projectId,
      referenceSelectionId,
      simplified,
      sourceFrameSelectionId,
      banded,
    ],
  );

  const followGeneration = useCallback(
    async (pending: PendingFirstFrameGeneration) => {
      const watchId = generationWatchId.current + 1;
      generationWatchId.current = watchId;
      onBusyChangeRef.current?.(true);
      setIsSubmitting(true);
      setGenerationStartedAt(pending.startedAt);
      setElapsedSeconds(
        Math.max(0, Math.floor((Date.now() - pending.startedAt) / 1000)),
      );
      setError("");
      setStatus("");
      try {
        const generated = await pending.promise;
        if (watchId !== generationWatchId.current) {
          return;
        }
        setStatus("候选首帧已更新，正在读取候选…");
        await load(generated, true);
        if (watchId === generationWatchId.current) setGenerationTask(null);
      } catch (requestError) {
        if (watchId !== generationWatchId.current) {
          return;
        }
        // 输入更新中/源画面确认过期都是建单前明确拒绝。其余异常可能已受理，复核前不能用新键再开一笔。
        const errorCode =
          requestError instanceof Error &&
          "code" in requestError &&
          typeof requestError.code === "string"
            ? requestError.code
            : undefined;
        const sourceFrameStale = errorCode === "SOURCE_FRAME_SELECTION_STALE";
        const sourceFrameUpdating = errorCode === "FIRST_FRAME_INPUTS_UPDATING";
        const rejectedBeforeEnqueue = sourceFrameUpdating || sourceFrameStale;
        if (sourceFrameStale || sourceFrameUpdating) {
          onSourceFrameRefreshRef.current?.();
        }
        if (!rejectedBeforeEnqueue) {
          setTaskRead({ key: taskReadKey, failed: true });
        }
        setError(
          sourceFrameStale
            ? SOURCE_FRAME_SELECTION_STALE_MESSAGE
            : requestError instanceof Error
              ? requestError.message
              : "生成人物置换首帧失败。",
        );
      } finally {
        if (watchId === generationWatchId.current) {
          setIsSubmitting(false);
          setGenerationStartedAt(null);
          onBusyChangeRef.current?.(false);
        }
      }
    },
    [load, taskReadKey],
  );

  useEffect(() => {
    if (confirmationInputContextRef.current === inputContext) {
      return;
    }
    confirmationInputContextRef.current = inputContext;
    confirmationLifecycleId.current += 1;
    setIsSubmitting(false);
  }, [inputContext]);

  useEffect(() => {
    let cancelled = false;
    currentCandidateVersionId.current = null;
    onBusyChangeRef.current?.(false);
    void (async () => {
      await load();
      if (cancelled) return;
      try {
        const task = await getLatestFirstFrameTask(projectId);
        if (cancelled) return;
        const currentVersion = currentCandidateVersionId.current;
        setGenerationTask(task);
        setTaskRead({
          key: taskReadKey,
          failed:
            task?.status === "SUCCEEDED" &&
            currentVersion !== undefined &&
            (!currentVersion || currentVersion !== task.result_version_id),
        });
        if (task && (task.status === "PENDING" || task.status === "RUNNING")) {
          void followGeneration({
            promise: resumeFirstFrameGeneration(
              projectId,
              task.id,
              setGenerationTask,
            ),
            startedAt: Date.parse(task.started_at ?? task.created_at),
          });
        } else if (
          task?.status === "SUCCEEDED" &&
          task.result_version_id !== null &&
          task.result_version_id === currentVersion
        ) {
          // Restore the selection suggestion without toggling upstream inputs
          // read-only; that toggle reloads their bindings and restarts this effect.
          await load(undefined, true);
        } else if (task?.status === "FAILED") {
          setError(task.error_message ?? "云端首帧生成失败，请重试。");
        }
      } catch {
        if (!cancelled) setTaskRead({ key: taskReadKey, failed: true });
      }
    })();
    return () => {
      cancelled = true;
      loadRequestId.current += 1;
      generationWatchId.current += 1;
    };
  }, [followGeneration, load, projectId, taskReadKey]);

  useEffect(
    () => () => {
      confirmationLifecycleId.current += 1;
      onBusyChangeRef.current?.(false);
    },
    [],
  );

  useEffect(() => {
    if (generationStartedAt === null) {
      return;
    }
    const updateElapsed = () => {
      setElapsedSeconds(
        Math.max(0, Math.floor((Date.now() - generationStartedAt) / 1000)),
      );
    };
    updateElapsed();
    const intervalId = window.setInterval(updateElapsed, 1000);
    return () => window.clearInterval(intervalId);
  }, [generationStartedAt]);

  const payload =
    materialReady && version ? readFirstFrameCandidates(version) : null;
  const aspectMatchesVersion =
    (payload?.aspect_ratio ?? "source") === aspectRatio &&
    Boolean(payload?.replace_scene) === replaceScene;
  const isHistoryVersion = Boolean(version && version.id !== latestVersionId);
  // 输入过期（b5）只锁最新候选的确认：历史版本仍可选可确认（问题3）。
  const isStaleLatestVersion = candidatesStale && !isHistoryVersion;
  const displayedReuse =
    materialReady && version?.id === reuse?.candidates_version_id
      ? reuse
      : undefined;
  const confirmationBlocked =
    candidateReadFailed ||
    (displayedReuse ? !canGenerate : isStaleLatestVersion);
  const selectedPreview = previewUrls[selectedAssetId];
  const comparisonReady =
    payload?.review_mode !== "HUMAN_CONFIRMATION" ||
    Boolean(
      payload.source_frame_asset_id &&
        previewUrls[payload.source_frame_asset_id] &&
        payload.character_reference_asset_ids?.length &&
        payload.character_reference_asset_ids.every((id) => previewUrls[id]),
    );

  async function handlePreviewError(assetId: string) {
    setPreviewUrls((current) =>
      Object.fromEntries(
        Object.entries(current).filter(([currentId]) => currentId !== assetId),
      ),
    );
    const retries = previewRetryCounts.current.get(assetId) ?? 0;
    if (retries >= 1) {
      return;
    }
    previewRetryCounts.current.set(assetId, retries + 1);
    try {
      const download = await getAssetDownloadUrl(assetId);
      setPreviewUrls((current) => ({ ...current, [assetId]: download.url }));
    } catch {
      // Leave the preview absent after the single bounded re-sign attempt.
    }
  }

  async function handleGenerate() {
    if (readOnly || contextLoading || !materialReady) {
      return;
    }
    if (!canGenerate) {
      setError("请先确认当前源画面和人物参考图，再生成新的置换首帧。");
      return;
    }
    if (
      displayedReuse &&
      !window.confirm(
        `可以免费复用现有首帧。重新生成一张预计消耗 ${batchCredits} 积分，确定继续吗？`,
      )
    )
      return;
    const binding = referenceSelection
      ? {
          character_version_id: referenceSelection.character_version_id,
          character_reference_selection_id: referenceSelection.id,
        }
      : {};
    setGenerationTask(null);
    const pending: PendingFirstFrameGeneration = {
      startedAt: Date.now(),
      promise: generateFirstFrames(
        projectId,
        {
          model: simplified ? "gpt-image-2" : model,
          // In simplified mode the server owns the stable business template.
          // Sending the UI placeholder here previously bypassed the stronger
          // contact-sheet/reference-role prompt assembly on the server.
          prompt: simplified ? undefined : prompt,
          quantity,
          replace_scene: replaceScene,
          ...(aspectRatio === "source" ? {} : { aspect_ratio: aspectRatio }),
          ...(shotCardVersionId
            ? { shot_card_version_id: shotCardVersionId }
            : {}),
          ...binding,
        },
        setGenerationTask,
      ),
    };
    await followGeneration(pending);
  }

  async function handleConfirm() {
    if (
      readOnly ||
      contextLoading ||
      !materialReady ||
      isSubmitting ||
      confirmationBlocked
    ) {
      return;
    }
    if (
      !selectedAssetId ||
      !selectedPreview ||
      !comparisonReady ||
      !aspectMatchesVersion
    ) {
      setError("请先加载候选首帧预览再确认。");
      return;
    }
    const submittedBindingKey = confirmationBindingKey;
    const submittedLifecycleId = confirmationLifecycleId.current;
    const isCurrentConfirmation = () =>
      submittedLifecycleId === confirmationLifecycleId.current &&
      submittedBindingKey === confirmationBindingKeyRef.current;
    onBusyChangeRef.current?.(true);
    setIsSubmitting(true);
    setError("");
    try {
      const selection = displayedReuse
        ? await confirmFirstFrame(projectId, selectedAssetId, {
            reuse: displayedReuse,
          })
        : isHistoryVersion && version
          ? await confirmFirstFrame(projectId, selectedAssetId, {
              candidatesVersionId: version.id,
            })
          : await confirmFirstFrame(projectId, selectedAssetId);
      if (!isCurrentConfirmation()) {
        return;
      }
      const selectedIndex = payload?.candidates.findIndex(
        (candidate) => candidate.asset_id === selectedAssetId,
      );
      if (displayedReuse) setCandidatesStale(false);
      setStatus(
        displayedReuse
          ? "已按新分镜确认首帧，本次复用未扣积分。"
          : isHistoryVersion
            ? `已确认首帧候选 ${(selectedIndex ?? 0) + 1}（基于旧输入生成），可继续生成视频。`
            : `已确认首帧候选 ${(selectedIndex ?? 0) + 1}，可继续生成视频。`,
      );
      onSelectionChange?.(selection);
    } catch (requestError) {
      if (!isCurrentConfirmation()) {
        return;
      }
      setError(
        requestError instanceof Error ? requestError.message : "确认首帧失败。",
      );
    } finally {
      if (isCurrentConfirmation()) {
        setIsSubmitting(false);
        onBusyChangeRef.current?.(false);
      }
    }
  }

  // 下列片段同时供常规布局与 banded（复刻页第 2 节三带）布局使用：
  // 两套布局的禁用条件、交互语义必须完全一致，只能有一份实现。
  const sceneSettings = simplified ? (
    <label>
      场景设置
      <select
        aria-label="场景设置"
        disabled={
          readOnly ||
          contextLoading ||
          !materialReady ||
          isSubmitting ||
          !canGenerate
        }
        value={replaceScene ? "replace" : "preserve"}
        onChange={(event) => {
          setReplaceScene(event.target.value === "replace");
          onSelectionChange?.(null);
        }}
      >
        <option value="preserve">保留原场景</option>
        <option value="replace">使用人物场景背景</option>
      </select>
    </label>
  ) : null;
  const aspectSettings = (
    <label>
      图片画幅
      <select
        aria-label="图片画幅"
        value={aspectRatio}
        disabled={
          readOnly ||
          contextLoading ||
          !materialReady ||
          isSubmitting ||
          !canGenerate
        }
        onChange={(event) => {
          setAspectRatio(event.target.value as typeof aspectRatio);
          onSelectionChange?.(null);
        }}
      >
        <option value="source">跟随原视频</option>
        <option value="9:16">9:16 · 竖屏</option>
        <option value="16:9">16:9 · 横屏</option>
        <option value="1:1">1:1 · 方图</option>
        <option value="3:4">3:4 · 竖图</option>
        <option value="4:3">4:3 · 横图</option>
      </select>
    </label>
  );
  const taskNotice = submissionUncertain ? (
    <p className="status-note">
      首帧结果待核对，请稍后返回原项目查看，无需重复提交。
    </p>
  ) : taskRead?.key === taskReadKey &&
    (taskRead.failed ||
      candidateReadFailed ||
      (taskActive && !isSubmitting)) ? (
    <p className="settings-error">
      {error ? <span>{error} </span> : null}
      {candidateReadFailed || taskStatus === "SUCCEEDED"
        ? "首帧候选暂未同步，请先读取已有成果，无需重新生成。"
        : "首帧任务状态暂未同步，请先核对原任务。"}
      <button
        type="button"
        disabled={contextLoading || isSubmitting}
        onClick={() => setTaskReadAttempt((attempt) => attempt + 1)}
      >
        重试读取首帧任务
      </button>
    </p>
  ) : !contextLoading && error ? (
    <p className="settings-error">{error}</p>
  ) : null;
  // 读取原任务前，素材就绪不代表可以再次付费。不要同时显示互相矛盾的指引。
  const showStatus =
    !contextLoading &&
    !taskNotice &&
    !taskActive &&
    taskRead?.key === taskReadKey;
  const generationPrice =
    batchCredits === null
      ? pricingError || "正在读取费用…"
      : `${displayedReuse ? "重新生成" : ""}预计 ${batchCredits} 积分/次`;
  const generateButton = (
    <button
      className={displayedReuse ? "secondary-button" : undefined}
      disabled={
        readOnly ||
        contextLoading ||
        !materialReady ||
        isSubmitting ||
        !canGenerate ||
        batchCredits === null
      }
      onClick={handleGenerate}
      type="button"
    >
      {generationStartedAt !== null
        ? "正在生成"
        : displayedReuse
          ? "付费重新生成"
          : payload
            ? banded
              ? "重新生成候选"
              : "再生成1张"
            : banded
              ? "生成候选首帧"
              : "生成1张首帧"}
    </button>
  );
  const confirmButton = (
    <button
      className={displayedReuse ? undefined : "secondary-button"}
      disabled={
        readOnly ||
        contextLoading ||
        !materialReady ||
        isSubmitting ||
        !selectedAssetId ||
        !selectedPreview ||
        !comparisonReady ||
        !aspectMatchesVersion ||
        confirmationBlocked
      }
      onClick={handleConfirm}
      type="button"
    >
      {displayedReuse
        ? "免费复用此首帧"
        : banded
          ? "确认此首帧"
          : "使用这张首帧"}
    </button>
  );
  const aspectChangedNote =
    !contextLoading && payload && !aspectMatchesVersion && !isSubmitting ? (
      <p className="status-note">画幅或场景已更改，请重新生成。</p>
    ) : null;
  const progressBlock =
    generationStartedAt !== null ? (
      <div className="first-frame-generation-progress" role="status">
        <div className="first-frame-generation-progress__heading">
          <strong>{firstFrameTaskStageLabel(generationTask)}</strong>
          <span>已等待 {elapsedSeconds} 秒</span>
        </div>
        <progress aria-label="人物置换首帧生成进度" />
        {generationTask && !simplified ? (
          <p>
            任务 {generationTask.id} · 第 {Math.max(1, generationTask.attempt)}{" "}
            次执行
          </p>
        ) : !generationTask ? (
          <p>正在提交…</p>
        ) : null}
        <p>可离开页面，返回后继续查看。</p>
      </div>
    ) : null;
  // 未接入正式生成服务是中性信息而非错误，用 info 样式与真实报错区分。
  const fakeProviderNote =
    payload?.provider === "fake" ? (
      <p className="creation-note-info">模拟输出：未接入正式生成服务。</p>
    ) : null;
  const comparisonBlock =
    payload?.review_mode === "HUMAN_CONFIRMATION" ? (
      <details className="first-frame-comparison" open={!simplified}>
        <summary>查看原图与人物参考</summary>
        <section aria-label="首帧对照确认" className="first-frame-options">
          <p>
            {payload.replace_scene
              ? "核对人物、背景和动作是否自然。"
              : "核对人物已替换，原场景和动作保持一致。"}
          </p>
          {[
            { id: payload.source_frame_asset_id, label: "原视频源画面" },
            ...(payload.character_reference_asset_ids ?? []).map((id) => ({
              id,
              label: "所选场景形象",
            })),
          ].map(({ id, label }) =>
            id ? (
              <figure key={id}>
                {previewUrls[id] ? (
                  <img
                    src={previewUrls[id]}
                    alt={label}
                    style={{
                      maxWidth: "100%",
                      maxHeight: 360,
                      objectFit: "contain",
                    }}
                    onError={() => void handlePreviewError(id)}
                  />
                ) : (
                  <p>{label}预览暂不可用，请刷新重试。</p>
                )}
                <figcaption>{label}</figcaption>
              </figure>
            ) : null,
          )}
        </section>
      </details>
    ) : null;
  const currentPreview =
    simplified && selectedPreview ? (
      <VideoPreview
        className="first-frame-current"
        frameRatio="adaptive"
        alt="当前首帧预览"
        poster={selectedPreview}
        onPosterError={() => void handlePreviewError(selectedAssetId)}
      />
    ) : null;
  const candidatesFieldset = payload ? (
    <fieldset className="first-frame-options">
      <legend>
        {readOnly
          ? "候选记录（素材预览需要下载权限）"
          : simplified
            ? "选择一张"
            : "查看候选效果，选择一张作为已确认首帧"}
      </legend>
      {payload.candidates.map((candidate, index) => (
        <FirstFrameOption
          candidate={candidate}
          checked={selectedAssetId === candidate.asset_id}
          disabled={
            readOnly ||
            contextLoading ||
            isSubmitting ||
            !previewUrls[candidate.asset_id]
          }
          index={index}
          key={candidate.asset_id}
          onSelect={() => {
            setSelectedAssetId(candidate.asset_id);
            // 换候选后，未完成的两段式覆盖确认必须重新开始。
          }}
          onPreviewError={() => void handlePreviewError(candidate.asset_id)}
          previewUrl={previewUrls[candidate.asset_id]}
          readOnly={readOnly}
        />
      ))}
      {!contextLoading &&
      !readOnly &&
      version &&
      (!comparisonReady ||
        payload.candidates.some(
          (candidate) => !previewUrls[candidate.asset_id],
        )) ? (
        <button
          type="button"
          disabled={isSubmitting}
          onClick={() => void load(version)}
        >
          重试预览
        </button>
      ) : null}
    </fieldset>
  ) : null;
  const historyBlock =
    !contextLoading && materialReady ? (
      <details
        open={!simplified}
        className="first-frame-history"
        aria-labelledby="first-frame-history-title"
      >
        <summary id="first-frame-history-title">历史版本</summary>
        {readOnly ? (
          <p className="status-note">只读身份不能生成或确认首帧。</p>
        ) : null}
        {history.length === 0 ? (
          <p className="file-note">暂无历史版本。</p>
        ) : null}
        <div className="first-frame-history-list">
          {history.map((historyVersion) => (
            <button
              className={
                historyVersion.id === version?.id
                  ? "history-version history-version--active"
                  : "history-version"
              }
              key={historyVersion.id}
              disabled={contextLoading || isSubmitting}
              onClick={() => void load(historyVersion)}
              type="button"
            >
              版本 #{historyVersion.version_number}
            </button>
          ))}
        </div>
      </details>
    ) : null; // 历史版本始终渲染，常规布局展开、简化布局折叠。

  /**
   * 三带布局（复刻页第 2 节右栏）：控制带 / 媒体带 / 操作带与左栏等位，
   * 两侧媒体框因此同尺寸且上下边对齐。候选与历史收在媒体带右侧的折叠侧栏
   * （空间不足时整块换行回媒体框下方），展开也不撑高媒体带、不破坏左右对齐。
   */
  if (banded) {
    return (
      <section
        className="first-frame-selection first-frame-selection--compact first-frame-selection--banded"
        aria-labelledby="first-frame-title"
      >
        <div>
          <h3 id="first-frame-title">人物置换首帧</h3>
        </div>
        <div className="band-ctrl">
          {sceneSettings}
          {aspectSettings}
        </div>
        <div className="first-frame-media-band">
          <div className="media-frame">
            {currentPreview ?? (
              <p className="file-note">
                {isSubmitting ? "正在生成首帧…" : "生成后在此确认。"}
              </p>
            )}
          </div>
          <details className="first-frame-band-extras" open>
            <summary>候选与历史</summary>
            {comparisonBlock}
            {candidatesFieldset}
            {historyBlock}
          </details>
        </div>
        <div className="band-act">
          {confirmButton}
          {generateButton}
          <span className="band-act__price">{generationPrice}</span>
        </div>
        {aspectChangedNote}
        {fakeProviderNote}
        {contextLoading ? (
          <p className="status-note">正在读取首帧候选</p>
        ) : null}
        {taskNotice}
        {generationBlockedReason && (
          <p className="status-note first-frame-blocked-reason" role="status">
            {generationBlockedReason}
          </p>
        )}
        {showStatus && status ? (
          <p className="setup-success">{status}</p>
        ) : null}
        {progressBlock}
      </section>
    );
  }

  return (
    <section
      className={
        simplified
          ? "first-frame-selection first-frame-selection--compact"
          : "first-frame-selection"
      }
      aria-labelledby="first-frame-title"
    >
      <div>
        <h3 id="first-frame-title">人物置换首帧</h3>
        {!simplified ? (
          <p>
            {legacyCharacterSelected
              ? "历史兼容人物 · 沿用冻结的人物快照。"
              : "由已确认的源画面与角色参考生成。"}
          </p>
        ) : null}
      </div>
      {!simplified ? (
        <div className="first-frame-controls">
          <label>
            首帧生成模式
            <select
              aria-label="首帧生成模式"
              disabled={
                readOnly ||
                contextLoading ||
                !materialReady ||
                isSubmitting ||
                !canGenerate
              }
              onChange={(event) =>
                setModel(event.target.value as FirstFrameModel)
              }
              value={model}
            >
              <option value="gpt-image-2">标准图像（默认）</option>
              <option value="nano-banana-pro-2k">高清图像</option>
            </select>
          </label>
          <label>
            候选数量
            <input
              aria-label="候选数量"
              disabled={readOnly || isSubmitting || !canGenerate}
              max="3"
              min="1"
              readOnly
              type="number"
              value={quantity}
            />
          </label>
        </div>
      ) : null}
      {!simplified ? (
        <label className="first-frame-prompt">
          首帧编辑提示词
          <textarea
            aria-label="首帧编辑提示词"
            disabled={
              readOnly ||
              contextLoading ||
              !materialReady ||
              isSubmitting ||
              !canGenerate
            }
            onChange={(event) => setPrompt(event.target.value)}
            rows={10}
            value={prompt}
          />
        </label>
      ) : null}
      <div className="source-frame-actions">
        <p>每次生成1张；选定1张用于视频合成。</p>
        <p>{generationPrice}</p>
        {sceneSettings}
        {aspectSettings}
        {generateButton}
        {confirmButton}
      </div>
      {aspectChangedNote}
      {progressBlock}
      {contextLoading ? <p className="status-note">正在读取首帧候选</p> : null}
      {taskNotice}
      {generationBlockedReason && (
        <p className="status-note first-frame-blocked-reason" role="status">
          {generationBlockedReason}
        </p>
      )}
      {showStatus && status ? <p className="setup-success">{status}</p> : null}
      {!contextLoading && materialReady && payload ? (
        <>
          {payload.project_appearance && !simplified ? (
            <aside
              className="project-appearance-summary"
              aria-label="本项目人物造型"
            >
              <div>
                <strong>本项目人物造型</strong>
                <span>
                  {payload.project_appearance.category === "SCENE_LOOK"
                    ? "所选场景形象"
                    : "后台自动匹配"}
                </span>
              </div>
              <p>{payload.project_appearance.outfit_description}</p>
              <small>{payload.project_appearance.selection_reason}</small>
            </aside>
          ) : null}
          {!simplified ? (
            <p className="file-note">
              当前模式：{modelLabel(payload.model)} ·{" "}
              {payload.provider === "fake" ? "测试模式" : "正式服务"}
            </p>
          ) : null}
          {fakeProviderNote}
          {comparisonBlock}
          {currentPreview}
          {candidatesFieldset}
        </>
      ) : null}
      {historyBlock}
    </section>
  );
}

function firstFrameTaskStageLabel(task: FirstFrameTask | null): string {
  switch (task?.stage) {
    case "QUEUED":
      return "正在排队";
    case "PREPARING":
      return "正在读取画面与人物";
    case "GENERATING":
      return "正在生成首帧";
    case "VERIFYING":
      return "正在准备预览";
    case "SUCCEEDED":
      return "首帧已生成，正在加载结果";
    case "FAILED":
      return "首帧生成失败";
    case "NEEDS_REVIEW":
      return "生成结果需要人工核对";
    default:
      return "正在提交人物置换首帧任务";
  }
}

function FirstFrameOption({
  candidate,
  checked,
  disabled,
  index,
  onSelect,
  onPreviewError,
  previewUrl,
  readOnly,
}: {
  candidate: FirstFrameCandidate;
  checked: boolean;
  disabled: boolean;
  index: number;
  onSelect: () => void;
  onPreviewError: () => void;
  previewUrl: string | undefined;
  readOnly: boolean;
}) {
  return (
    <label
      className={
        checked
          ? "source-frame-option source-frame-option--selected"
          : "source-frame-option"
      }
    >
      <input
        checked={checked}
        disabled={disabled}
        name="first-frame"
        onChange={onSelect}
        type="radio"
        value={candidate.asset_id}
      />
      <VideoPreview
        fitContainer
        frameRatio="adaptive"
        alt={`首帧候选 ${index + 1}`}
        onPosterError={onPreviewError}
        poster={previewUrl}
        fallback={readOnly ? "预览不可用" : "预览加载失败"}
      />
      <span>
        <strong>首帧候选 {index + 1}</strong>
        <small>
          {candidate.quality?.passed === false
            ? "未通过自动质检，请仔细核对人物、服装和肢体后再选择。"
            : "检查人物、服装和肢体。"}
        </small>
      </span>
    </label>
  );
}

function modelLabel(model: FirstFrameModel) {
  return model === "gpt-image-2" ? "标准图像" : "高清图像";
}
