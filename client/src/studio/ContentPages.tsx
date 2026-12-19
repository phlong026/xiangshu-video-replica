import { invoke, isTauri } from "@tauri-apps/api/core";
import type { ReactNode, RefObject, SyntheticEvent } from "react";
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  ScriptFromAudioTask,
  TrainingMaterialPublicItem,
  ViralImportPurpose,
  ViralImportTask,
  ViralPlatform,
  ViralVideoItem,
} from "../api";
import {
  acceptPartialReplicaPipeline,
  cancelReplicaPipeline,
  confirmFirstFrame,
  confirmReplicaPipeline,
  createMaterialUploadIntent,
  createPublishRecord,
  createViralImportTask,
  customerVisibleErrorMessage,
  downloadMaterialAsset,
  downloadVideoToFile,
  fetchCoverStyles,
  fetchReplicaPipeline,
  fetchViralVideoMedia,
  findActiveReplicaPipeline,
  generateCoverFromTemplate,
  getAssetDownloadUrl,
  getRegenerationQuote,
  getReplicaPreflight,
  getStudioDraft,
  getViralImportTask,
  initiateReplicaPipeline,
  initiateUploadedReplicaPipeline,
  listReplicaPipelineCharacters,
  listTrainingMaterials,
  listViralFavorites,
  listViralVideos,
  openViralVideoDetail,
  putMaterial,
  quoteReplicaPipeline,
  quoteReplicaTotal,
  type ReplicaPipelineCharacter,
  type ReplicaPipelineQuote,
  type ReplicaPipelineStatus,
  type ReplicaPreflight,
  readShotConsistencyIssues,
  regenerateReplicaPipeline,
  removeViralFavorite,
  resolveMaterials,
  saveStudioDraft,
  saveViralFavorite,
  trainingMaterialCoverUrls,
  trainingMaterialDownloadUrl,
} from "../api";
import { openWalletIfInsufficientCredits } from "../insufficientCredits";
import { VideoPreview } from "../VideoPreview";
import {
  AdaptiveReplicaGuide,
  openReplicaGuideManually,
  ReplicaDefaultSummary,
  ReplicaDetailActions,
  replicaPreference,
  saveReplicaPreference,
  shouldShowReplicaGuide,
} from "./AdaptiveReplicaSetup";
import {
  CopyExtractionAction,
  copyQuoteText,
  persistViralDetailUrl,
  useCopyExtractionTask,
  useCopyQuote,
  viralCopySource,
} from "./CopyExtractionControls";
import { useStudio } from "./context";
import { studioAssetFromMaterial, studioVideoFromViral } from "./live";
import {
  type CloudPublishAccount,
  canUseLocalPublishAccounts,
  type LocalPublishAccount,
  listCloudPublishAccounts,
  listLocalPublishAccounts,
  onPublishAccountsChanged,
  openLocalPublishAccount,
} from "./localPublishAccounts";
import { OralReplicaControl } from "./OralReplicaControl";
import {
  AccountAvatar,
  PlatformLogo,
  publishPlatformNames,
} from "./PlatformLogo";
import { PublishCopyField } from "./PublishCopyField";
import {
  KUAISHOU_VERIFICATION_MESSAGE,
  PublishRecordsPanel,
} from "./PublishRecordsPanel";
import { createDraft } from "./state";
import {
  replicaDeliverySyncLabel,
  replicaSubmissionReviewLabel,
  taskHasDeliverable,
} from "./taskResults";
import type {
  ReplicaSource,
  StudioAsset,
  StudioPublishDraft,
  StudioVideo,
} from "./types";
import {
  Button,
  Empty,
  Field,
  formatTaskTime,
  Hint,
  Icon,
  Media,
  Panel,
  StudioDialog,
} from "./ui";
import {
  awaitViralCacheReady,
  CACHE_BADGE_LABELS,
  cacheAvailable,
  cacheProgressRatio,
  clearViralCache,
  enforceViralCacheLimit,
  ensureViralCacheForVideo,
  formatCacheBytes,
  listViralCache,
  openViralCacheFolder,
  reclaimViralCache,
  useViralAutoCache,
  useViralCacheProgress,
  type ViralCachedItem,
  type ViralCacheProgress,
  viralCacheKey,
  viralCacheLocalUrl,
} from "./viralCache";
import {
  clearViralImportIdempotencyKey,
  previousViralImportIdempotencyKey,
  shouldClearViralImportIdempotencyKey,
  VIRAL_IMPORT_POLLING_TIMEOUT_MESSAGE,
  ViralImportPollingTimeoutError,
  viralImportIdempotencyKey,
} from "./viralImport";
import { isPublishedViralVideo } from "./viralVisibility";
import "./content.css";

/** MATERIAL-PERF-A（P0-1）：分页按钮窗口化——始终含首末页与当前页 ±1，
 * 其余以「…」折叠，页数多时不再渲染整排页码按钮。 */
export function visiblePageButtons(
  page: number,
  pages: number,
): (number | "…")[] {
  if (pages <= 7) {
    return Array.from({ length: pages }, (_, index) => index + 1);
  }
  const wanted = new Set<number>(
    [1, pages, page - 1, page, page + 1].filter(
      (value) => value >= 1 && value <= pages,
    ),
  );
  const ordered = [...wanted].sort((a, b) => a - b);
  const entries: (number | "…")[] = [];
  let previous = 0;
  for (const value of ordered) {
    if (previous && value - previous > 1) entries.push("…");
    entries.push(value);
    previous = value;
  }
  return entries;
}

function formatCount(value: number | null) {
  if (value === null) return "—";
  return value >= 10000
    ? `${(value / 10000).toFixed(1).replace(".0", "")}万`
    : value.toLocaleString("zh-CN");
}

const viralInitialCount = 12;
const viralPageSize = 12;

function viralIdentity(video: StudioVideo) {
  return video.platformKey && video.nativeId
    ? `${video.platformKey}:${video.nativeId}`
    : video.id;
}

function apiErrorCode(error: unknown) {
  if (!error || typeof error !== "object" || !("code" in error)) return;
  return typeof error.code === "string" ? error.code : undefined;
}

function viralDetailParams():
  | { platform: ViralPlatform; videoId: string }
  | undefined {
  const params = new URLSearchParams(window.location.search);
  const platform = params.get("viralPlatform");
  const videoId = params.get("viralVideoId")?.trim();
  if (
    (platform === "douyin" ||
      platform === "wechat_channels" ||
      platform === "xiaohongshu") &&
    videoId
  ) {
    return { platform, videoId };
  }
  return undefined;
}

function viralLikesLabel(video: StudioVideo) {
  return video.likes == null
    ? "—"
    : (video.likeDisplay ?? formatCount(video.likes));
}

function viralMetricLabel(value: number | null | undefined) {
  return value == null ? "—" : formatCount(value);
}

function viralPublishLabel(video: StudioVideo) {
  if (video.publishedDisplay) return video.publishedDisplay;
  if (video.publishedAt) {
    return new Date(video.publishedAt * 1000).toLocaleDateString("zh-CN", {
      month: "numeric",
      day: "numeric",
    });
  }
  return "";
}

function ViralPoster({ video }: { video: StudioVideo }) {
  return (
    <VideoPreview
      poster={video.poster}
      className="viral-poster"
      fitContainer
      fallback={<Icon name="video" />}
    />
  );
}

type ViralPlayback =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "playing"; src: string }
  | { status: "error"; message: string };

/** 点击播放：真实平台视频先走媒体管线，测试夹具可直接使用 playUrl。 */
function useViralPlayback(
  video?: StudioVideo,
  active = true,
  onActivate?: () => void,
) {
  const [playback, setPlayback] = useState<ViralPlayback>({ status: "idle" });
  const activeRef = useRef(active);
  const requestIdRef = useRef(0);
  const loadingRef = useRef(false);
  const activate = () => {
    activeRef.current = true;
    onActivate?.();
  };

  useEffect(() => {
    activeRef.current = active;
    if (!active) {
      requestIdRef.current += 1;
      loadingRef.current = false;
      setPlayback((current) =>
        current.status === "loading" ? { status: "idle" } : current,
      );
    }
  }, [active]);

  const playFromStorage = async () => {
    if (!video?.platformKey || !video.nativeId || loadingRef.current) return;
    activate();
    const requestId = ++requestIdRef.current;
    loadingRef.current = true;
    setPlayback({ status: "loading" });
    try {
      // §6.3：只播**本地已缓存**的视频，服务器不再参与播放。
      const localUrl = await viralCacheLocalUrl(
        video.platformKey,
        video.nativeId,
      );
      if (requestId !== requestIdRef.current || !activeRef.current) return;
      if (localUrl) {
        setPlayback({ status: "playing", src: localUrl });
        return;
      }
      // 未命中本地缓存：后台照常把缓存踢起来（二次播放/离线更快，数据源是
      // 云端归档不计费），同时直接向服务端要签名地址流式播放——人工推送
      // 模式下已上架的素材必然已归档，播放不再以本地缓存为前提。
      void ensureViralCacheForVideo(video).catch(() => {
        // 失败状态由卡片角标呈现，这里不再重复提示。
      });
      try {
        const media = await fetchViralVideoMedia(
          video.platformKey,
          video.nativeId,
          "video",
        );
        if (requestId !== requestIdRef.current || !activeRef.current) return;
        setPlayback({ status: "playing", src: media.url });
      } catch (cause) {
        if (requestId === requestIdRef.current && activeRef.current) {
          setPlayback({
            status: "error",
            message:
              cause instanceof Error && cause.message
                ? cause.message
                : "视频暂时无法播放，请稍后重试",
          });
        }
      }
    } catch {
      if (requestId === requestIdRef.current && activeRef.current) {
        setPlayback({
          status: "error",
          message: "视频暂时无法播放，请稍后重试",
        });
      }
    } finally {
      if (requestId === requestIdRef.current) loadingRef.current = false;
    }
  };
  const play = async () => {
    if (!video || playback.status !== "idle") return;
    if (video.platformKey && video.nativeId) {
      await playFromStorage();
      return;
    }
    if (video.playUrl) {
      activate();
      setPlayback({ status: "playing", src: video.playUrl });
      return;
    }
    setPlayback({ status: "error", message: "视频暂时无法播放，请稍后重试" });
  };
  const markFailed = () => {
    setPlayback({ status: "error", message: "视频播放失败，请重试" });
  };
  return {
    playback,
    play,
    retry: playFromStorage,
    markFailed,
    activate,
  };
}

/** 封面区（参考 CardCover）：点击原位播放，缓冲态整窗进度条，失败可重试。 */
function ViralCover({
  video,
  playing,
  loading,
  src,
  onPlay,
  onRetry,
  onPlaybackError,
  onNativePlay,
  playerRef,
  error,
  cacheProgress,
  onOpenDetail,
}: {
  video: StudioVideo;
  playing: boolean;
  loading: boolean;
  src?: string;
  onPlay: () => void;
  onRetry: () => void;
  onPlaybackError: () => void;
  onNativePlay: () => void;
  playerRef: RefObject<HTMLVideoElement | null>;
  error?: string;
  cacheProgress?: ViralCacheProgress;
  onOpenDetail: () => void;
}) {
  const publish = viralPublishLabel(video);
  return (
    <div
      className={`viral-card-cover ${playing ? "is-playing" : ""}`}
      title={playing ? undefined : "播放"}
    >
      {playing ? (
        <VideoPreview
          ref={playerRef}
          autoPlay
          controls
          playsInline
          src={src}
          poster={video.poster}
          title={video.title}
          onError={onPlaybackError}
          onPlay={onNativePlay}
        />
      ) : (
        <button
          type="button"
          className="viral-card-cover-trigger"
          onClick={error ? onRetry : onPlay}
          aria-label={`${error ? "重试播放" : "播放"} ${video.title}`}
          disabled={loading}
        >
          <ViralPoster video={video} />
          <span className="viral-card-scrim" aria-hidden="true" />
          <span className="viral-card-playbtn" aria-hidden="true">
            ▶
          </span>
          {loading && <span className="viral-card-loading">准备中…</span>}
          {error && (
            <span className="viral-card-loading" role="status">
              {error}
            </span>
          )}
        </button>
      )}
      <span className="viral-card-platform">
        <PlatformLogo platform={video.platform} size={18} /> {video.platform}
      </span>
      <span className="viral-card-duration">{video.duration}</span>
      {cacheProgress && <ViralCacheBadge progress={cacheProgress} />}
      {!playing && (
        <div className="viral-card-overlay">
          <div className="viral-card-overlay-text">
            <h3>
              <button
                type="button"
                className="viral-card-title"
                onClick={onOpenDetail}
              >
                {video.title}
              </button>
            </h3>
          </div>
          <ViralStatsRow video={video} />
          <div className="viral-card-overlay-author">
            {video.authorAvatar ? (
              <img alt="" loading="lazy" src={video.authorAvatar} />
            ) : (
              <i>{(video.author || "无").slice(0, 1)}</i>
            )}
            <span>{video.author}</span>
            {video.verified && <em title="认证作者">✓</em>}
            {publish && <time>{publish}</time>}
          </div>
        </div>
      )}
    </div>
  );
}

/** 统计行（参考统计行四字段常显）：点赞 / 评论 / 转发 / 收藏。 */
function ViralStatsRow({
  video,
  detail = false,
}: {
  video: StudioVideo;
  detail?: boolean;
}) {
  const stats: Array<[string, string, string]> = [
    ["heart", "点赞", viralLikesLabel(video)],
    ["comment", "评论", viralMetricLabel(video.comments)],
    ["share", "转发", viralMetricLabel(video.shares)],
    ["star", "收藏", viralMetricLabel(video.collections)],
  ];
  if (detail) {
    return (
      <dl className="viral-detail-stats" aria-label="原平台互动数据">
        {stats.map(([icon, label, value]) => (
          <div key={icon}>
            <dt>
              <Icon name={icon} size={18} />
              {label === "收藏"
                ? "原平台收藏"
                : label === "转发"
                  ? "分享"
                  : label}
            </dt>
            <dd title={label}>{value}</dd>
          </div>
        ))}
      </dl>
    );
  }
  return (
    <div className="viral-card-stats">
      {stats.map(([icon, label, value]) => (
        <span key={icon} title={label}>
          <Icon name={icon} size={13} />
          {value}
        </span>
      ))}
    </div>
  );
}

function ViralDescription({ video }: { video: StudioVideo }) {
  // 有的来源将发布全文放在标题中；只做展示回退，不改写或丢弃原文。
  const description = video.description?.trim() || video.title.trim();
  const tags = video.tags ?? [];
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const paragraph = useRef<HTMLParagraphElement>(null);
  const descriptionId = useId();
  useEffect(() => {
    setExpanded(false);
    const element = paragraph.current;
    if (!element || !description) return;
    const measure = () => {
      const lineHeight = Number.parseFloat(
        getComputedStyle(element).lineHeight,
      );
      const collapsedHeight =
        (Number.isFinite(lineHeight) ? lineHeight : 24) * 3;
      setOverflowing(element.scrollHeight > collapsedHeight + 1);
    };
    measure();
    if (typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(measure);
      observer.observe(element);
      return () => observer.disconnect();
    }
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [description]);

  if (!description && !tags.length) return null;
  return (
    <section className="viral-detail-description" aria-label="视频描述">
      {description && (
        <>
          <h2>视频描述</h2>
          <p
            className={expanded ? "is-expanded" : undefined}
            id={descriptionId}
            ref={paragraph}
          >
            {description}
          </p>
          {overflowing && (
            <Button
              variant="quiet"
              aria-expanded={expanded}
              aria-controls={descriptionId}
              onClick={() => setExpanded((value) => !value)}
            >
              {expanded ? "收起" : "展开全文"}
            </Button>
          )}
        </>
      )}
      {tags.length > 0 && (
        <ul className="viral-detail-tags" aria-label="视频话题">
          {tags.map((tag) => (
            <li key={tag}>{tag.startsWith("#") ? tag : `#${tag}`}</li>
          ))}
        </ul>
      )}
    </section>
  );
}

export const REPLICA_STAGE_LABELS: Record<string, string> = {
  ENQUEUED: "排队中",
  IMPORTING: "导入参考素材",
  ANALYZING: "拆解分镜与文案",
  SCRIPT_VERSIONING: "保存文案",
  FIRST_FRAMING: "准备人物首帧",
  COMPOSING: "合成最终提示词",
  AWAIT_CONFIRM: "待确认费用",
  GENERATING: "生成视频中",
  NEEDS_REVIEW: "待核对",
  NEEDS_REVIEW_SETTLED: "待核对（已收口）",
  DRAINING: "收尾中",
  DELIVERED: "已交付",
  DELIVERED_PARTIAL: "已交付（部分）",
  FAILED: "失败",
  CANCELLED: "已放弃",
  EXPIRED: "已过期",
};

// NEEDS_REVIEW_SETTLED 仍有可能通过原任务的结果恢复而交付。
const REPLICA_TERMINAL_STATUSES = new Set([
  "DELIVERED",
  "DELIVERED_PARTIAL",
  "FAILED",
  "CANCELLED",
  "EXPIRED",
]);

/**
 * 全自动复刻入口与状态控制（M8 v1）.
 *
 * 一键发起：导入→拆解→首帧→合成提示词全程自动；到达确认点显示预估积分，
 * 用户确认后才建批次扣费（资金闸门在前端只做展示与确认，校验在服务端）。
 * 复用本账号默认人物，但每次启动前重新读取可用版本；失效时要求重选。
 */
function ReplicaFramePreview({
  assetId,
  alt,
  choice,
}: {
  assetId: string;
  alt: string;
  choice?: { label: string; disabled: boolean; onClick: () => void };
}) {
  const [url, setUrl] = useState<string>();
  const [loadedUrl, setLoadedUrl] = useState<string>();
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let current = true;
    setUrl(undefined);
    setLoadedUrl(undefined);
    setFailed(false);
    void getAssetDownloadUrl(assetId, { fresh: attempt > 0 }).then(
      (result) => {
        if (current) setUrl(result.url);
      },
      () => {
        if (current) setFailed(true);
      },
    );
    return () => {
      current = false;
    };
  }, [assetId, attempt]);
  if (failed)
    return (
      <Button variant="quiet" onClick={() => setAttempt((value) => value + 1)}>
        重试加载{alt}
      </Button>
    );
  return url ? (
    <div className="replica-opening-preview">
      <img
        className="replica-opening-frame"
        src={url}
        alt={alt}
        onLoad={() => setLoadedUrl(url)}
        onError={() => setFailed(true)}
      />
      {choice && (
        <Button
          variant="outline"
          disabled={choice.disabled || loadedUrl !== url}
          onClick={choice.onClick}
        >
          {choice.label}
        </Button>
      )}
    </div>
  ) : (
    <p role="status">正在读取{alt}…</p>
  );
}

function ReplicaPipelineControl({
  video,
  uploadedSource,
  requested,
  onRequest,
  onHandled,
  presentation = "default",
  secondaryAction,
}: {
  video: ReplicaSource;
  uploadedSource?: {
    projectId: string;
    assetId: string;
    sourceFilename?: string;
  };
  requested: boolean;
  onRequest: () => void;
  onHandled: () => void;
  presentation?: "default" | "detail";
  secondaryAction?: ReactNode;
}) {
  const { notify, user, state, navigate, refresh } = useStudio();
  const sourcePlatform = uploadedSource ? "upload" : video.platformKey;
  const sourceId = uploadedSource?.assetId ?? video.nativeId;
  const [pipelineId, setPipelineId] = useState<string | null>(null);
  const [status, setStatus] = useState<ReplicaPipelineStatus | null>(null);
  const [progressUnavailable, setProgressUnavailable] = useState(false);
  const terminal = REPLICA_TERMINAL_STATUSES.has(status?.status ?? "");
  const [quote, setQuote] = useState<ReplicaPipelineQuote | null>(null);
  const [reviewedVersion, setReviewedVersion] = useState<string>();
  const [quoteError, setQuoteError] = useState<string | null>(null);
  const [quoteAgeMs, setQuoteAgeMs] = useState(0);
  const [busy, setBusy] = useState(false);
  const [characters, setCharacters] = useState<
    ReplicaPipelineCharacter[] | null
  >(null);
  const [characterId, setCharacterId] = useState("");
  const [editDefaultsOnly, setEditDefaultsOnly] = useState(false);
  const [defaultCharacter, setDefaultCharacter] = useState<{
    accountId: string;
    character?: ReplicaPipelineCharacter;
    loading?: boolean;
    unavailable?: boolean;
  }>();
  const currentDefault =
    defaultCharacter?.accountId === user.id ? defaultCharacter : undefined;
  useEffect(() => {
    if (presentation !== "detail") return;
    let cancelled = false;
    const accountId = user.id;
    const saved = replicaPreference(accountId, "short-character");
    if (!saved) {
      setDefaultCharacter({ accountId });
      return;
    }
    setDefaultCharacter({ accountId, loading: true });
    void listReplicaPipelineCharacters()
      .then(({ characters: available }) => {
        if (
          cancelled ||
          replicaPreference(accountId, "short-character") !== saved
        )
          return;
        const character = available.find(
          (item) => item.characterVersionId === saved,
        );
        setDefaultCharacter({ accountId, character, unavailable: !character });
      })
      .catch(() => {
        if (
          !cancelled &&
          replicaPreference(accountId, "short-character") === saved
        )
          setDefaultCharacter({ accountId, unavailable: true });
      });
    return () => {
      cancelled = true;
    };
  }, [presentation, user.id]);
  const startRef = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const [recovering, setRecovering] = useState(true);
  const [recoveryError, setRecoveryError] = useState(false);
  const [blockingPipelineId, setBlockingPipelineId] = useState<string>();
  const [followingBlocking, setFollowingBlocking] = useState(false);
  const [recoveryAttempt, setRecoveryAttempt] = useState(0);
  const [preflight, setPreflight] = useState<ReplicaPreflight>();
  const durationMs = video.durationMs;

  // biome-ignore lint/correctness/useExhaustiveDependencies: 用户点击重试时重新核对档位和费用。
  useEffect(() => {
    if (typeof durationMs !== "number") return;
    let current = true;
    setPreflight(undefined);
    void getReplicaPreflight("video", durationMs).then(
      (result) => {
        if (!current) return;
        setPreflight(
          result.unavailableReason ||
            (result.analysisCredits !== undefined &&
              result.firstFrameCredits !== undefined)
            ? result
            : { unavailableReason: "复刻费用数据不完整，请重试。" },
        );
      },
      () => {
        if (current)
          setPreflight({ unavailableReason: "暂时无法读取复刻档位和费用。" });
      },
    );
    return () => {
      current = false;
    };
  }, [durationMs, recoveryAttempt, user.id]);
  const feeEstimate =
    preflight?.analysisCredits !== undefined &&
    preflight.firstFrameCredits !== undefined
      ? `拆解预估 ${preflight.analysisCredits} 积分，首帧 ${preflight.firstFrameQuantity ?? 0} 张预估 ${preflight.firstFrameCredits} 积分。`
      : null;

  // biome-ignore lint/correctness/useExhaustiveDependencies: 用户点击重试时重新执行恢复查询。
  useEffect(() => {
    let cancelled = false;
    setRecovering(true);
    setRecoveryError(false);
    if (!sourcePlatform || !sourceId) {
      setRecovering(false);
      return;
    }
    void findActiveReplicaPipeline(sourcePlatform, sourceId)
      .then((result) => {
        if (!cancelled) {
          setPipelineId(result.pipelineId);
          setBlockingPipelineId(result.blockingPipelineId);
          setFollowingBlocking(false);
        }
      })
      .catch(() => {
        if (!cancelled) setRecoveryError(true);
      })
      .finally(() => {
        if (!cancelled) setRecovering(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sourcePlatform, sourceId, recoveryAttempt]);

  useEffect(() => {
    // 操作期间停下轮询，清理函数会丢弃操作前发出、操作后才抵达的旧响应。
    if (!pipelineId || busy || terminal) return;
    let cancelled = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const next = await fetchReplicaPipeline(pipelineId);
        if (cancelled) return;
        if (next?.id !== pipelineId) throw new Error("复刻任务响应不匹配。");
        setStatus(next);
        setProgressUnavailable(false);
        if (next.acceptedAttempt) {
          const { characterVersionId, key } = next.acceptedAttempt;
          const scope = `adaptive-short:${next.platform}:${next.videoId}:${characterVersionId}`;
          clearViralImportIdempotencyKey(user.id, scope, key);
        }
        // 报价不随轮询自动续发（评审 M8-r1#3）：进入待确认时取一次，
        // 用户核对的是这一份；过期后由「重新核价」显式刷新。
        if (
          next.status === "AWAIT_CONFIRM" &&
          next.totalQuoteConfirmed !== true &&
          !quote
        ) {
          try {
            const fresh = await quoteReplicaPipeline(pipelineId);
            if (!cancelled) {
              setQuote(fresh);
              setQuoteError(null);
              setQuoteAgeMs(0);
            }
          } catch (cause) {
            // 报价失败不能静默（评审 M8-r3#4）：价格变化等错误要显式展示，
            // 且「放弃」操作不依赖报价成功。
            if (!cancelled) {
              setQuoteError(
                cause instanceof Error ? cause.message : "报价获取失败",
              );
            }
          }
        }
        if (REPLICA_TERMINAL_STATUSES.has(next.status)) return;
      } catch {
        if (cancelled) return;
        setProgressUnavailable(true);
      }
      if (!cancelled) timer = window.setTimeout(tick, 5000);
    };
    void tick();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [pipelineId, quote, user.id, busy, terminal]);

  // 报价 300 秒有效期：倒计时用于置灰确认。
  useEffect(() => {
    if (!quote || status?.status !== "AWAIT_CONFIRM") return;
    const timer = window.setInterval(
      () => setQuoteAgeMs((age) => age + 1000),
      1000,
    );
    return () => window.clearInterval(timer);
  }, [quote, status?.status]);

  const submitPreparation = async (characterVersionId: string) => {
    if (
      !sourcePlatform ||
      !sourceId ||
      startRef.current ||
      !feeEstimate ||
      preflight?.unavailableReason
    )
      return;
    setCharacters(null);
    let submissionStarted = false;
    startRef.current = true;
    setBusy(true);
    try {
      // 总报价和发起共享同一幂等键；网络重试不得重新授权或换价。
      const scope = `adaptive-short:${sourcePlatform}:${sourceId}:${characterVersionId}`;
      const previousKey = previousViralImportIdempotencyKey(user.id, scope);
      if (previousKey) {
        const previous = await findActiveReplicaPipeline(
          sourcePlatform,
          sourceId,
          previousKey,
        );
        if (!mounted.current) return;
        if (previous.pipelineId) {
          clearViralImportIdempotencyKey(user.id, scope, previousKey);
          setPipelineId(previous.pipelineId);
          return;
        }
      }
      const attemptKey =
        previousKey ?? viralImportIdempotencyKey(user.id, scope);
      const total = await quoteReplicaTotal({
        platform: sourcePlatform,
        videoId: sourceId,
        characterVersionId,
        projectId: uploadedSource?.projectId,
        idempotencyKey: attemptKey,
      });
      if (!mounted.current) return;
      const quoteNumbers = [
        total.analysisCredits,
        total.firstFrameCredits,
        total.firstFrameQuantity,
        total.generationCredits,
        total.totalCredits,
        total.durationSeconds,
      ];
      if (
        !total.quoteToken ||
        quoteNumbers.some((value) => !Number.isInteger(value) || value < 0) ||
        total.totalCredits !==
          total.analysisCredits +
            total.firstFrameCredits +
            total.generationCredits ||
        total.durationSeconds < 4 ||
        total.durationSeconds > 30 ||
        total.firstFrameQuantity !== 3
      ) {
        throw new Error("复刻总报价数据不完整，请重试。");
      }
      const acknowledged = window.confirm(
        `复刻总报价（最高 ${total.totalCredits} 积分）\n` +
          `拆解 ${total.analysisCredits}，首帧 ${total.firstFrameCredits}（${total.firstFrameQuantity} 张），` +
          `成片 ${total.generationCredits}，时长 ${total.durationSeconds} 秒。\n` +
          "确认后将按本报价发起任务，重试不会自动换价。是否确认？",
      );
      if (!acknowledged) {
        clearViralImportIdempotencyKey(user.id, scope, attemptKey);
        return;
      }
      submissionStarted = true;
      const created = uploadedSource
        ? await initiateUploadedReplicaPipeline({
            projectId: uploadedSource.projectId,
            sourceAssetId: uploadedSource.assetId,
            ...(uploadedSource.sourceFilename
              ? { sourceFilename: uploadedSource.sourceFilename }
              : {}),
            characterVersionId,
            idempotencyKey: attemptKey,
            totalQuoteToken: total.quoteToken,
            maxTotalCredits: total.totalCredits,
          })
        : await initiateReplicaPipeline({
            platform: sourcePlatform,
            videoId: sourceId,
            characterVersionId,
            idempotencyKey: attemptKey,
            totalQuoteToken: total.quoteToken,
            maxTotalCredits: total.totalCredits,
          });
      clearViralImportIdempotencyKey(user.id, scope, attemptKey);
      if (!mounted.current) return;
      setPipelineId(created.id);
      notify("AI 视频复刻已启动，后台处理中。");
      refresh();
    } catch (cause) {
      if (mounted.current) {
        notify(customerVisibleErrorMessage(cause, "全自动复刻发起失败"));
        // 响应丢失时，服务端可能已受理；先恢复任务，再开放下一次发起。
        if (submissionStarted) {
          setRecoveryAttempt((attempt) => attempt + 1);
        }
      }
    } finally {
      startRef.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const loadCharacters = async (choose: boolean) => {
    if (startRef.current) return;
    startRef.current = true;
    setBusy(true);
    try {
      const result = await listReplicaPipelineCharacters();
      if (!mounted.current) return;
      const saved = replicaPreference(user.id, "short-character");
      const validated = result.characters.find(
        (item) => item.characterVersionId === saved,
      );
      setDefaultCharacter({
        accountId: user.id,
        character: validated,
        unavailable: Boolean(saved && !validated),
      });
      if (!choose && validated) {
        startRef.current = false;
        await submitPreparation(validated.characterVersionId);
        return;
      }
      setCharacterId(validated?.characterVersionId ?? "");
      setEditDefaultsOnly(choose);
      setCharacters(result.characters);
    } catch (cause) {
      if (mounted.current)
        notify(
          cause instanceof Error ? cause.message : "人物列表暂不可用，请重试。",
        );
    } finally {
      startRef.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const startWhenReady = useRef(() => {});
  startWhenReady.current = () => {
    onHandled();
    if (
      !pipelineId &&
      !blockingPipelineId &&
      !recoveryError &&
      !characters &&
      feeEstimate &&
      !preflight?.unavailableReason
    )
      void loadCharacters(false);
  };
  useEffect(() => {
    if (requested && !recovering && preflight) startWhenReady.current();
  }, [requested, recovering, preflight]);

  const confirmGeneration = async () => {
    if (!pipelineId || !quote || startRef.current || progressUnavailable)
      return;
    if (quoteAgeMs > 300_000) {
      notify("报价已过期，请点击「重新核价」");
      return;
    }
    startRef.current = true;
    setBusy(true);
    try {
      const accepted = await confirmReplicaPipeline(pipelineId, quote);
      if (!mounted.current) return;
      setStatus(
        (current) =>
          current && {
            ...current,
            status: accepted.status,
            batchId: accepted.batchId,
          },
      );
      notify("已确认，开始生成视频");
      setQuote(null);
    } catch (cause) {
      if (!mounted.current) return;
      setProgressUnavailable(true);
      notify(
        customerVisibleErrorMessage(cause, "确认结果待核对，正在同步原任务。"),
      );
    } finally {
      startRef.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const requote = async () => {
    if (!pipelineId) return;
    setBusy(true);
    try {
      const fresh = await quoteReplicaPipeline(pipelineId);
      if (!mounted.current) return;
      setQuote(fresh);
      setQuoteError(null);
      setQuoteAgeMs(0);
    } catch (cause) {
      if (mounted.current)
        notify(cause instanceof Error ? cause.message : "报价刷新失败");
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const abandon = async () => {
    if (!pipelineId) return;
    setBusy(true);
    try {
      await cancelReplicaPipeline(pipelineId);
      if (!mounted.current) return;
      notify("已放弃全自动复刻（已产出内容保留在项目中）");
      setPipelineId(null);
      setStatus(null);
      setQuote(null);
      setQuoteError(null);
      setRecoveryAttempt((attempt) => attempt + 1);
    } catch (cause) {
      if (mounted.current)
        notify(cause instanceof Error ? cause.message : "放弃失败");
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  if (!pipelineId) {
    if (blockingPipelineId) {
      return (
        <div className="replica-pipeline-review">
          <p>另一个视频的自动复刻正在进行。可以继续处理该任务。</p>
          <Button
            variant="primary"
            onClick={() => {
              setFollowingBlocking(true);
              setPipelineId(blockingPipelineId);
            }}
          >
            继续已有复刻
          </Button>
          {presentation === "detail" && secondaryAction}
        </div>
      );
    }
    if (recoveryError) {
      return (
        <div role="alert">
          已有复刻任务查询失败，请重试。
          <Button
            variant="outline"
            onClick={() => setRecoveryAttempt((value) => value + 1)}
          >
            重新检查任务
          </Button>
          {presentation === "detail" && secondaryAction}
        </div>
      );
    }
    const primaryAction = (
      <Button
        disabled={
          busy ||
          recovering ||
          !feeEstimate ||
          Boolean(preflight?.unavailableReason)
        }
        variant="primary"
        onClick={onRequest}
      >
        {busy
          ? "准备中…"
          : presentation === "detail"
            ? "一键自动复刻"
            : "全自动复刻"}
      </Button>
    );
    return (
      <>
        {preflight?.unavailableReason && (
          <p role="alert">
            {preflight.unavailableReason}
            <Button
              variant="quiet"
              onClick={() => setRecoveryAttempt((attempt) => attempt + 1)}
            >
              重新检查档位和费用
            </Button>
          </p>
        )}
        {presentation === "detail" ? (
          <ReplicaDetailActions
            settings={
              <ReplicaDefaultSummary
                label="默认人物"
                name={
                  currentDefault?.character
                    ? `${currentDefault.character.name} · 版本 ${currentDefault.character.versionNumber}`
                    : undefined
                }
                loading={currentDefault?.loading}
                unavailable={currentDefault?.unavailable}
                disabled={busy || recovering}
                onChoose={() => void loadCharacters(true)}
              />
            }
            secondaryAction={secondaryAction}
            feeNote={
              feeEstimate
                ? `${feeEstimate}选择人物后可查看含成片的总价。`
                : preflight?.unavailableReason
                  ? "自动复刻暂不可用，可选择手动复刻。"
                  : "正在核对复刻档位和费用。"
            }
          >
            {primaryAction}
          </ReplicaDetailActions>
        ) : (
          <>
            {primaryAction}
            <Button
              disabled={busy || recovering}
              variant="quiet"
              onClick={() => void loadCharacters(true)}
            >
              更换默认人物
            </Button>
          </>
        )}
        {characters && (
          <StudioDialog
            title="设置 AI 视频默认人物"
            onClose={() => setCharacters(null)}
          >
            {characters.length ? (
              <>
                <Field label="人物版本">
                  <select
                    value={characterId}
                    onChange={(event) => setCharacterId(event.target.value)}
                  >
                    <option value="">请选择</option>
                    {characters.map((item) => (
                      <option
                        key={item.characterVersionId}
                        value={item.characterVersionId}
                      >
                        {item.name} · 版本 {item.versionNumber}
                      </option>
                    ))}
                  </select>
                </Field>
                <Button
                  variant="primary"
                  disabled={!characterId || busy}
                  onClick={() => {
                    saveReplicaPreference(
                      user.id,
                      "short-character",
                      characterId,
                    );
                    setDefaultCharacter({
                      accountId: user.id,
                      character: characters.find(
                        (item) => item.characterVersionId === characterId,
                      ),
                    });
                    if (editDefaultsOnly) setCharacters(null);
                    else void submitPreparation(characterId);
                  }}
                >
                  {editDefaultsOnly ? "保存默认人物" : "保存默认人物并继续"}
                </Button>
              </>
            ) : (
              <p>没有可用人物版本，请先在人物库创建并发布人物。</p>
            )}
          </StudioDialog>
        )}
      </>
    );
  }
  const reviewLabel = status && replicaSubmissionReviewLabel(status);
  const deliverySyncLabel = status && replicaDeliverySyncLabel(status);
  const canRegenerate = status?.batchId && status.canRegenerate !== false;
  const rawFirstFrame = status?.stageDetail?.firstFrame;
  const firstFrame =
    rawFirstFrame && typeof rawFirstFrame === "object"
      ? (rawFirstFrame as Record<string, unknown>)
      : null;
  const rawFrameReview = firstFrame?.review;
  const frameReview =
    !reviewLabel &&
    status?.status === "FIRST_FRAMING" &&
    rawFrameReview &&
    typeof rawFrameReview === "object"
      ? (rawFrameReview as Record<string, unknown>)
      : null;
  const candidatesVersionId =
    typeof frameReview?.candidatesVersionId === "string"
      ? frameReview.candidatesVersionId
      : undefined;
  const frameCandidates = Array.isArray(frameReview?.assetIds)
    ? frameReview.assetIds.filter((id): id is string => typeof id === "string")
    : [];
  const sourceFrameAssetId =
    typeof firstFrame?.sourceFrameAssetId === "string"
      ? firstFrame.sourceFrameAssetId
      : undefined;
  const rawOpeningShot = firstFrame?.openingShot;
  const openingShot =
    rawOpeningShot && typeof rawOpeningShot === "object"
      ? Object.values(rawOpeningShot)
          .filter((value): value is string => typeof value === "string")
          .join(" · ")
      : "";
  const sourceFrameTime =
    typeof firstFrame?.sourceFrameTimeSeconds === "number"
      ? firstFrame.sourceFrameTimeSeconds.toFixed(2)
      : undefined;
  const openOriginalProject = (forStoryboard = false) => {
    if (!status?.projectId) return;
    const importedAssetId =
      (followingBlocking ? undefined : uploadedSource?.assetId) ??
      (typeof status.stageDetail?.sourceAssetId === "string"
        ? status.stageDetail.sourceAssetId
        : undefined);
    refresh();
    navigate("replica", {
      ...(forStoryboard ? { storyboardReviewProjectId: status.projectId } : {}),
      draft:
        state.draft.projectId === status.projectId
          ? state.draft
          : {
              ...createDraft(),
              projectId: status.projectId,
              sourceId:
                importedAssetId ?? (followingBlocking ? undefined : video.id),
              sourceAssetId: importedAssetId,
            },
    });
  };
  const selectFrame = async (assetId: string) => {
    if (!status?.projectId || !candidatesVersionId || startRef.current) return;
    startRef.current = true;
    setBusy(true);
    try {
      await confirmFirstFrame(status.projectId, assetId, {
        candidatesVersionId,
        allowUnverified: true,
      });
      if (mounted.current) setReviewedVersion(candidatesVersionId);
    } catch (cause) {
      if (mounted.current)
        notify(customerVisibleErrorMessage(cause, "首帧确认失败，请重试。"));
    } finally {
      startRef.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  const recoverGeneration = async (action: "regenerate" | "accept") => {
    if (
      !pipelineId ||
      !status?.batchId ||
      deliverySyncLabel ||
      startRef.current ||
      progressUnavailable
    )
      return;
    startRef.current = true;
    setBusy(true);
    try {
      if (action === "regenerate") {
        if (!canRegenerate) return;
        const price = await getRegenerationQuote("batch", status.batchId);
        if (
          !mounted.current ||
          !window.confirm(
            `将沿用原提示词。要使用最新普通话规则，请先重新合成最终稿。本次重新生成预估 ${price.estimated_credits} 积分，是否继续？`,
          )
        )
          return;
        const accepted = await regenerateReplicaPipeline(pipelineId, price);
        if (!mounted.current) return;
        setStatus({
          ...status,
          status: accepted.status,
          batchId: accepted.batchId,
        });
      } else {
        const accepted = await acceptPartialReplicaPipeline(pipelineId);
        if (!mounted.current) return;
        setStatus({ ...status, status: accepted.status });
      }
      refresh();
    } catch (cause) {
      if (!mounted.current) return;
      setProgressUnavailable(true);
      notify(
        customerVisibleErrorMessage(cause, "操作结果待核对，正在同步原任务。"),
      );
    } finally {
      startRef.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  const reviewDetail = status?.stageDetail?.storyboardReview;
  const storyboardIssues = readShotConsistencyIssues(
    reviewDetail && typeof reviewDetail === "object" && "issues" in reviewDetail
      ? reviewDetail.issues
      : undefined,
  );
  const waitingForStoryboard =
    status?.status === "ANALYZING" && storyboardIssues.length > 0;
  const label = waitingForStoryboard
    ? `拆解已完成，${storyboardIssues.length} 处待确认`
    : candidatesVersionId
      ? "候选首帧待确认"
      : status
        ? (REPLICA_STAGE_LABELS[status.status] ?? status.status)
        : "启动中…";
  const quoteStale = quoteAgeMs > 300_000;
  const fees = status?.feeSummary;
  return (
    <div className="replica-pipeline-panel">
      {followingBlocking && (
        <div className="replica-pipeline-actions">
          <p>正在查看另一个视频的复刻任务。</p>
          <Button
            variant="quiet"
            disabled={busy}
            onClick={() => {
              setPipelineId(null);
              setStatus(null);
              setQuote(null);
              setQuoteError(null);
              setRecoveryAttempt((attempt) => attempt + 1);
            }}
          >
            返回当前视频
          </Button>
        </div>
      )}
      <p role="status">
        全自动复刻：{deliverySyncLabel ?? reviewLabel ?? label}
      </p>
      {progressUnavailable && (
        <p role="alert">复刻进度暂未同步，正在自动核对原任务。请勿重新提交。</p>
      )}
      {reviewLabel && <p>已保留原任务，核对期间无需重复提交。</p>}
      {pipelineId && (
        <Button variant="quiet" onClick={() => navigate("tasks")}>
          查看任务进度
        </Button>
      )}
      {waitingForStoryboard && status?.projectId ? (
        <div className="replica-pipeline-review">
          <ul>
            {storyboardIssues.map((issue) => (
              <li key={`${issue.code}:${issue.shot_id ?? ""}:${issue.message}`}>
                {issue.shot_id ? `${issue.shot_id}：` : ""}
                {issue.message}
              </li>
            ))}
          </ul>
          <Button
            variant="primary"
            disabled={busy}
            onClick={() => openOriginalProject(true)}
          >
            确认分镜后继续
          </Button>
          <Button variant="quiet" disabled={busy} onClick={abandon}>
            放弃
          </Button>
          <p className="admin-hint">修正并保存后会自动继续，无需重新拆解。</p>
        </div>
      ) : null}
      {candidatesVersionId && status?.projectId && (
        <div className="replica-pipeline-review">
          {openingShot && <p>第一镜头 · {openingShot}</p>}
          {sourceFrameAssetId && (
            <ReplicaFramePreview
              assetId={sourceFrameAssetId}
              alt={sourceFrameTime ? `原片 ${sourceFrameTime} 秒` : "原片画面"}
            />
          )}
          <p>选一张与第一镜头衔接的首帧，再核对成片费用。</p>
          <div className="replica-opening-candidates">
            {frameCandidates.map((assetId, index) => (
              <ReplicaFramePreview
                key={assetId}
                assetId={assetId}
                alt={`候选首帧 ${index + 1}`}
                choice={{
                  label:
                    reviewedVersion === candidatesVersionId
                      ? "已提交确认"
                      : `使用候选 ${index + 1}`,
                  disabled:
                    busy ||
                    progressUnavailable ||
                    reviewedVersion === candidatesVersionId,
                  onClick: () => void selectFrame(assetId),
                }}
              />
            ))}
          </div>
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => openOriginalProject()}
          >
            打开原项目
          </Button>
          <Button variant="quiet" disabled={busy} onClick={abandon}>
            放弃
          </Button>
        </div>
      )}
      {status?.status === "AWAIT_CONFIRM" &&
      status.totalQuoteConfirmed !== true ? (
        <div className="replica-pipeline-review">
          {status.promptText ? (
            <details>
              <summary>最终提示词（核对后确认）</summary>
              <p>{status.promptText}</p>
            </details>
          ) : null}
          {status.scriptText ? (
            <details>
              <summary>口播文案终稿</summary>
              <p>{status.scriptText}</p>
            </details>
          ) : null}
          {status.firstFrameAssetId ? (
            <>
              {openingShot && <p>第一镜头 · {openingShot}</p>}
              {firstFrame?.preservedOpening === true && (
                <p>直接保留原片开场，本次无需生图。</p>
              )}
              <div className="replica-opening-candidates">
                {sourceFrameAssetId && (
                  <ReplicaFramePreview
                    assetId={sourceFrameAssetId}
                    alt={
                      sourceFrameTime
                        ? `原片 ${sourceFrameTime} 秒`
                        : "原片画面"
                    }
                  />
                )}
                {firstFrame?.preservedOpening !== true && (
                  <ReplicaFramePreview
                    assetId={status.firstFrameAssetId}
                    alt="已确认首帧"
                  />
                )}
              </div>
            </>
          ) : null}
          {quote ? (
            <p className="admin-hint">
              费用：已结算 {fees?.settledCredits ?? 0} 积分 · 仍预占{" "}
              {fees?.reservedCredits ?? 0} 积分 · 本次新增{" "}
              {quote.estimatedCredits} 积分 （{quote.priceTier}，
              {quote.durationSeconds} 秒）
            </p>
          ) : null}
          {quoteError ? (
            <p className="admin-hint" role="alert">
              {quoteError}
            </p>
          ) : null}
          <div className="replica-pipeline-actions">
            <Button
              disabled={busy || progressUnavailable || quoteStale || !quote}
              variant="primary"
              onClick={confirmGeneration}
            >
              {!quote
                ? "正在获取报价…"
                : quoteStale
                  ? "报价已过期"
                  : `确认并生成（预估 ${quote.estimatedCredits} 积分）`}
            </Button>
            <Button disabled={busy} variant="outline" onClick={requote}>
              重新核价
            </Button>
            <Button disabled={busy} variant="quiet" onClick={abandon}>
              放弃
            </Button>
          </div>
        </div>
      ) : null}
      {status && ["FAILED", "CANCELLED", "EXPIRED"].includes(status.status) ? (
        <div className="replica-pipeline-actions">
          <p className="admin-hint">
            {typeof status.stageDetail?.failureMessage === "string"
              ? status.stageDetail.failureMessage
              : status.projectId
                ? "任务已结束，可在项目里转手动继续处理。"
                : "任务已结束。"}
          </p>
          {fees && (
            <p className="admin-hint">
              拆解与首帧已结算 {fees.settledCredits} 积分，仍预占{" "}
              {fees.reservedCredits} 积分。
            </p>
          )}
          <p className="admin-hint">
            原任务已停止，不会自动重试或新增扣费。
            {status.projectId
              ? "打开原项目可查看已有成果。"
              : "原项目暂不可用。"}
            重新发起会重新报价，确认后将重新拆解并按新任务计费。
          </p>
          {status.projectId && (
            <Button
              variant="primary"
              disabled={busy}
              onClick={() => openOriginalProject()}
            >
              打开原项目继续
            </Button>
          )}
          <Button
            disabled={busy}
            variant="outline"
            onClick={() => {
              // 重新发起 = 新尝试（评审 M8-r2#6/M8-r3#5）：换幂等键并清空
              // 状态与报价，回到入口按钮；网络结果不确定时用户可先留在
              // 本页重试原键（放弃路径亦会清键）。
              setPipelineId(null);
              setStatus(null);
              setQuote(null);
              setQuoteError(null);
            }}
          >
            重新发起
          </Button>
        </div>
      ) : null}
      {status?.status === "NEEDS_REVIEW_SETTLED" && !deliverySyncLabel && (
        <div className="replica-pipeline-review">
          <p>
            本次生成未交付全部成果。
            {status.projectId && "可打开原项目查看。"}
            {canRegenerate ? "可核对价格后重新生成。" : "暂不能付费重新生成。"}
          </p>
          <div className="replica-pipeline-actions">
            {Boolean(status.deliverableCount) && (
              <Button
                variant="primary"
                disabled={busy || progressUnavailable}
                onClick={() => void recoverGeneration("accept")}
              >
                接受已有成果
              </Button>
            )}
            {canRegenerate && (
              <Button
                variant="outline"
                disabled={busy || progressUnavailable}
                onClick={() => void recoverGeneration("regenerate")}
              >
                重新生成
              </Button>
            )}
            {status.projectId && (
              <Button
                variant="outline"
                disabled={busy}
                onClick={() => openOriginalProject()}
              >
                打开原项目
              </Button>
            )}
          </div>
        </div>
      )}
      {status && ["DELIVERED", "DELIVERED_PARTIAL"].includes(status.status) ? (
        <p className="admin-hint" role="status">
          {status.reviewRequired
            ? "成片已生成，仍需人工复核。请到任务详情检查画面并试听原声。"
            : "成片已生成，可在任务中心查看与下载。请在任务详情核对成片。"}
        </p>
      ) : null}
      {presentation === "detail" &&
        secondaryAction &&
        !candidatesVersionId &&
        !deliverySyncLabel &&
        status?.status !== "FAILED" && (
          <div className="replica-detail-actions">{secondaryAction}</div>
        )}
    </div>
  );
}

export function ViralFavoriteButton({
  video,
  savedFromServer,
  onSavedChange,
  compact = false,
}: {
  video: StudioVideo;
  savedFromServer?: boolean;
  onSavedChange?: (saved: boolean) => void;
  compact?: boolean;
}) {
  const { state, review, notify, patchState, user } = useStudio();
  const [saved, setSaved] = useState(
    savedFromServer ?? state.favorites.includes(video.id),
  );
  const [savingOperation, setSavingOperation] = useState<{
    accountId: string;
    operationId: number;
  }>();
  const accountRef = useRef(user.id);
  const operationRef = useRef(0);
  if (accountRef.current !== user.id) {
    accountRef.current = user.id;
    operationRef.current += 1;
  }
  const saving = Boolean(
    savingOperation &&
      savingOperation.accountId === user.id &&
      savingOperation.operationId === operationRef.current,
  );
  useEffect(() => {
    if (savedFromServer !== undefined) setSaved(savedFromServer);
  }, [savedFromServer]);
  useEffect(() => {
    return () => {
      operationRef.current += 1;
    };
  }, []);

  const toggle = async () => {
    if (saving) return;
    const operation = {
      accountId: user.id,
      operationId: ++operationRef.current,
    };
    const isCurrent = () =>
      accountRef.current === operation.accountId &&
      operationRef.current === operation.operationId;
    const nextSaved = !saved;
    if (!isCurrent()) return;
    setSaved(nextSaved);
    onSavedChange?.(nextSaved);
    patchState({
      favorites: nextSaved
        ? [...new Set([...state.favorites, video.id])]
        : state.favorites.filter((id) => id !== video.id),
    });
    if (review || !video.platformKey || !video.nativeId) return;
    setSavingOperation(operation);
    try {
      if (nextSaved) {
        await saveViralFavorite(video.platformKey, video.nativeId);
      } else {
        await removeViralFavorite(video.platformKey, video.nativeId);
      }
    } catch {
      if (!isCurrent()) return;
      setSaved(saved);
      onSavedChange?.(saved);
      patchState({
        favorites: saved
          ? [...new Set([...state.favorites, video.id])]
          : state.favorites.filter((id) => id !== video.id),
      });
      notify("收藏失败，已恢复原状态");
    } finally {
      if (isCurrent()) setSavingOperation(undefined);
    }
  };

  return (
    <Button
      variant="outline"
      className={compact ? "viral-card-favorite" : undefined}
      aria-label={`收藏 ${video.title}`}
      aria-pressed={saved}
      title={saved ? "取消收藏" : "收藏视频"}
      disabled={saving}
      onClick={() => void toggle()}
    >
      <Icon name="star" size={18} />
      {!compact && (saved ? "已收藏" : "收藏")}
    </Button>
  );
}

/** 缓存占用与清理入口（决策 #16 下载管理面板的轻量版）。非桌面端不渲染。
 * 占用信息会挤占爆款列表的视觉主线，默认折叠，只留一个安静的入口。 */
function ViralCacheUsage({ revision }: { revision: number }) {
  const [items, setItems] = useState<ViralCachedItem[] | null>(null);
  const [expanded, setExpanded] = useState(false);
  // biome-ignore lint/correctness/useExhaustiveDependencies: revision 是刻意的重载触发器——缓存完成数变化时重新读一次占用，effect 体内不需要用到它。
  useEffect(() => {
    if (!cacheAvailable()) return;
    let cancelled = false;
    void listViralCache()
      .then((next) => {
        if (!cancelled) setItems(next);
      })
      .catch(() => {
        // 读不到就当没有缓存：这只是只读的状态展示，不值得打断浏览。
      });
    return () => {
      cancelled = true;
    };
  }, [revision]);
  if (!cacheAvailable() || items === null) return null;
  if (!expanded) {
    return (
      <div className="viral-cache-usage">
        <Button variant="quiet" onClick={() => setExpanded(true)}>
          缓存管理
        </Button>
      </div>
    );
  }
  const totalBytes = items.reduce((sum, item) => sum + item.bytes, 0);
  return (
    <div className="viral-cache-usage" role="status">
      <span>
        本地已缓存 {items.length} 条 · 占用 {formatCacheBytes(totalBytes)}
      </span>
      <Button variant="quiet" onClick={() => void openViralCacheFolder()}>
        打开缓存目录
      </Button>
      <Button
        variant="quiet"
        disabled={items.length === 0}
        title="只删除本地缓存文件，需要时才重新缓存"
        onClick={() => {
          void clearViralCache("all").then(() => setItems([]));
        }}
      >
        清空本地缓存
      </Button>
      <Button variant="quiet" onClick={() => setExpanded(false)}>
        收起
      </Button>
    </div>
  );
}

/** 缓存角标 + 细进度条（决策 #16）。总长度未知时只画角标，不画进度条。 */
function ViralCacheBadge({ progress }: { progress: ViralCacheProgress }) {
  const label = CACHE_BADGE_LABELS[progress.state];
  // 失败/未就绪都带上原因：角标只有四个字，细节放悬浮说明里。
  const hint = progress.error ?? label;
  const ratio = cacheProgressRatio(progress);
  return (
    <>
      <span className={`viral-card-cache is-${progress.state}`} title={hint}>
        {label}
      </span>
      {progress.state === "downloading" && (
        <span aria-hidden="true" className="viral-card-cache-track">
          {ratio !== null && (
            <i
              className="viral-card-cache-fill"
              style={{ width: `${Math.round(ratio * 100)}%` }}
            />
          )}
        </span>
      )}
    </>
  );
}

export function ViralCard({
  video,
  active,
  onActivate,
  savedFromServer,
  onFavoriteChange,
  availability = "available",
  cacheProgress,
  detailReturnTo = "viral",
}: {
  video: StudioVideo;
  active: boolean;
  onActivate: () => void;
  savedFromServer?: boolean;
  onFavoriteChange?: (saved: boolean) => void;
  availability?: ViralVideoItem["availability"];
  cacheProgress?: ViralCacheProgress;
  /** 详情页返回目标：爆款页列表默认 viral，工作台内嵌卡片回到 workbench。 */
  detailReturnTo?: "viral" | "workbench";
}) {
  const { review, navigate, notify, openLive } = useStudio();
  const playerRef = useRef<HTMLVideoElement | null>(null);
  const [downloadBusy, setDownloadBusy] = useState(false);
  // 一键复刻爆款按钮常驻（用户拍板 2026-11-15）：按时长在详情页意图里分流
  // ——≤30s 走 AI 视频复刻，>30s 走数字人口播路线，不再按门槛隐藏入口。
  const { playback, play, retry, markFailed, activate } = useViralPlayback(
    video,
    active,
    onActivate,
  );
  useEffect(() => {
    if (!active) playerRef.current?.pause();
  }, [active]);
  const openDetail = () => {
    navigate("viral-detail", {
      selectedVideoId: video.id,
      returnTo: detailReturnTo,
    });
    persistViralDetailUrl(video);
  };
  const beginDownload = () => {
    if (availability !== "available") {
      notify("该视频已不可用，无法下载");
      return;
    }
    if (review) {
      notify("审核模式仅演示，不执行下载");
      return;
    }
    if (!video.platformKey || !video.nativeId) {
      notify("该视频缺少可下载的平台标识");
      return;
    }
    if (downloadBusy) return;
    const platformKey = video.platformKey;
    const nativeId = video.nativeId;
    setDownloadBusy(true);
    void (async () => {
      try {
        if (!cacheAvailable()) {
          const media = await fetchViralVideoMedia(
            platformKey,
            nativeId,
            "video",
          );
          const result = await downloadVideoToFile(
            async () => media.url,
            `${(video.title || nativeId).slice(0, 40)}.mp4`,
          );
          if (result.status === "saved") notify("视频已保存到所选位置");
          else if (result.status === "started")
            notify("已开始下载，请在新窗口完成保存");
          return;
        }
        await ensureViralCacheForVideo({ platformKey, nativeId });
        await awaitViralCacheReady(platformKey, nativeId);
        const assetUrl = await viralCacheLocalUrl(platformKey, nativeId);
        if (!assetUrl) {
          notify("本地缓存尚未就绪，请稍后重试。");
          return;
        }
        const filename = `${(video.title || nativeId).slice(0, 40)}.mp4`;
        const result = await downloadVideoToFile(
          async () => assetUrl,
          filename,
        );
        if (result.status === "saved") notify("视频已保存到所选位置");
        else if (result.status === "started")
          notify("已开始下载，请在新窗口完成保存");
      } catch (cause) {
        if (
          !openWalletIfInsufficientCredits(cause, {
            notify,
            openWallet: () => openLive("wallet"),
          })
        ) {
          notify(cause instanceof Error ? cause.message : "下载失败，请重试。");
        }
      } finally {
        setDownloadBusy(false);
      }
    })();
  };
  return (
    <article className="viral-card">
      <ViralCover
        video={video}
        playing={playback.status === "playing"}
        loading={playback.status === "loading"}
        src={playback.status === "playing" ? playback.src : undefined}
        onPlay={play}
        onRetry={retry}
        onPlaybackError={markFailed}
        onNativePlay={activate}
        playerRef={playerRef}
        error={playback.status === "error" ? playback.message : undefined}
        cacheProgress={cacheProgress}
        onOpenDetail={openDetail}
      />
      <ViralFavoriteButton
        compact
        video={video}
        savedFromServer={savedFromServer}
        onSavedChange={onFavoriteChange}
      />
      <div className="viral-card-body">
        {/* 布局重设计（用户拍板 2026-11-15）：标题/统计/标签全部浮层压在封面
            上（见 ViralCover 的 overlay-text），卡片高度由封面 9:16 统一决定，
            不再被下方文字撑出参差；统计来源元数据行整体取消。body 只留按钮
            区，等宽两列。 */}
        <div className="content-card-actions">
          {/* 一键复刻爆款=卡片主 CTA，常驻按时长分流：≤30s 直接 AI 视频复刻，
              >30s 直接数字人口播路线（详见详情页意图消费）。 */}
          <Button
            variant="primary"
            aria-label={`一键复刻爆款：${video.title}`}
            onClick={() => {
              navigate("viral-detail", {
                selectedVideoId: video.id,
                returnTo: detailReturnTo,
                viralReplicateIntent: true,
              });
              persistViralDetailUrl(video);
            }}
          >
            一键复刻爆款
          </Button>
          {video.platformKey && video.nativeId ? (
            <Button
              variant="outline"
              aria-label={`提取文案：${video.title}`}
              onClick={() => {
                navigate("viral-detail", {
                  selectedVideoId: video.id,
                  returnTo: detailReturnTo ?? "viral",
                  viralExtractIntent: true,
                });
                persistViralDetailUrl(video);
              }}
            >
              提取文案
            </Button>
          ) : null}
          <Button variant="quiet" onClick={openDetail}>
            查看详情
          </Button>
          <Button
            variant="outline"
            aria-label={`下载视频 ${video.title}`}
            disabled={downloadBusy}
            onClick={beginDownload}
          >
            {downloadBusy ? "准备中…" : "下载视频"}
          </Button>
        </div>
        {availability !== "available" && (
          <p className="viral-media-status is-error" role="status">
            该视频已不可用
          </p>
        )}
      </div>
    </article>
  );
}

export function ViralPage() {
  const { data, review, updateData, user } = useStudio();
  const accountId = user.id;
  const [platform, setPlatform] = useState<"抖音" | "视频号" | "小红书">(
    "抖音",
  );
  const [sort, setSort] = useState<"热门优先" | "最新">("热门优先");
  const [scope, setScope] = useState<"all" | "favorites">("all");
  const [searchInput, setSearchInput] = useState("");
  const [submittedSearch, setSubmittedSearch] = useState("");
  const keyword = scope === "all" ? submittedSearch : "";
  const [searchResults, setSearchResults] = useState<{
    key: string;
    ids: Set<string>;
  }>();
  const [visibleCount, setVisibleCount] = useState(viralInitialCount);
  const [activeVideoId, setActiveVideoId] = useState<string>();
  const [listError, setListError] = useState<string>();
  const [refreshStatus, setRefreshStatus] = useState<string>();
  const [listLoading, setListLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [nextCursor, setNextCursor] = useState<string>();
  const [hasMore, setHasMore] = useState(false);
  const [listReloadRevision, setListReloadRevision] = useState(0);
  const [homepageNow, setHomepageNow] = useState(Date.now);
  const [homepageClockOffset, setHomepageClockOffset] = useState(0);
  const homepageClockOffsetRef = useRef(homepageClockOffset);
  homepageClockOffsetRef.current = homepageClockOffset;
  const [nextHomepageChange, setNextHomepageChange] = useState<string | null>(
    null,
  );
  const [favoriteKeys, setFavoriteKeys] = useState(new Set<string>());
  const [availabilityByKey, setAvailabilityByKey] = useState(
    new Map<string, ViralVideoItem["availability"]>(),
  );
  const sentinelRef = useRef<HTMLButtonElement | null>(null);
  const listRequestRef = useRef(0);
  const loadingMoreRef = useRef(false);
  const listReloadRevisionRef = useRef(listReloadRevision);
  listReloadRevisionRef.current = listReloadRevision;
  const platformKey: ViralPlatform =
    platform === "抖音"
      ? "douyin"
      : platform === "小红书"
        ? "xiaohongshu"
        : "wechat_channels";
  const sortKey = sort === "最新" ? "latest" : "hot";
  const paginationContextKey = JSON.stringify([
    accountId,
    scope,
    platformKey,
    sortKey,
    keyword,
  ]);
  const paginationContextKeyRef = useRef(paginationContextKey);
  const paginationOperationRef = useRef(0);
  const activePaginationContextRef = useRef({
    key: `${paginationContextKey}:${listReloadRevision}`,
    operationId: 0,
  });
  const renderedPaginationContextKey = `${paginationContextKey}:${listReloadRevision}`;
  if (activePaginationContextRef.current.key !== renderedPaginationContextKey) {
    activePaginationContextRef.current = {
      key: renderedPaginationContextKey,
      operationId: ++paginationOperationRef.current,
    };
  }
  const renderedPaginationContext = activePaginationContextRef.current;
  const confirmedPaginationContextRef = useRef<
    typeof renderedPaginationContext | undefined
  >(undefined);
  const paginationSnapshotsRef = useRef(
    new Map<string, { nextCursor?: string; hasMore: boolean }>(),
  );
  paginationContextKeyRef.current = paginationContextKey;

  // 首页缓存与公共列表共用推送标记；私有导入和历史抓取不进入客户目录。
  const curated = useMemo(
    () =>
      data.videos.filter(
        (item) =>
          isPublishedViralVideo(item, homepageNow) &&
          (availabilityByKey.get(viralIdentity(item)) ?? "available") ===
            "available",
      ),
    [data.videos, homepageNow, availabilityByKey],
  );
  useEffect(() => {
    if (review) return;
    const now = Math.max(homepageNow, Date.now() - homepageClockOffset);
    const boundaries = [
      nextHomepageChange,
      ...data.videos.flatMap((item) =>
        item.platformKey === platformKey && item.pushedAt
          ? [item.homepageStartsAt, item.homepageEndsAt]
          : [],
      ),
    ]
      .filter((value): value is string => Boolean(value))
      .map(Date.parse)
      .filter((value) => Number.isFinite(value) && value > now);
    const refresh = () => {
      // 先移除过期条目；网络失败也不能把已到期内容留在公共列表。
      setHomepageNow(Date.now() - homepageClockOffset);
      setListReloadRevision((revision) => revision + 1);
    };
    const timer = boundaries.length
      ? window.setTimeout(
          refresh,
          Math.min(Math.min(...boundaries) - now, 2_147_000_000),
        )
      : undefined;
    const onVisibility = () => {
      if (document.visibilityState === "visible") refresh();
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [
    data.videos,
    homepageClockOffset,
    homepageNow,
    nextHomepageChange,
    platformKey,
    review,
  ]);
  const shown = useMemo(() => {
    const source = curated;
    return source
      .filter(
        (item) =>
          item.platform === platform &&
          (scope !== "favorites" || favoriteKeys.has(viralIdentity(item))) &&
          (!keyword ||
            (review
              ? [item.title, item.author, item.description].some((value) =>
                  value?.toLowerCase().includes(keyword.toLowerCase()),
                )
              : searchResults?.key === paginationContextKey &&
                searchResults.ids.has(item.id))),
      )
      .sort((left, right) => {
        // API已按完整首页顺序分页；再次按点赞排序会把管理员移到首位的内容挤走。
        if (scope === "all" && !review) return 0;
        if (sort === "热门优先") {
          return (
            (scope === "all"
              ? (left.homepageRank ?? 2147483647) -
                (right.homepageRank ?? 2147483647)
              : 0) ||
            (right.likes ?? -1) - (left.likes ?? -1) ||
            left.id.localeCompare(right.id, undefined, { numeric: true })
          );
        }
        return (right.publishedAt ?? 0) - (left.publishedAt ?? 0);
      });
  }, [
    curated,
    favoriteKeys,
    keyword,
    paginationContextKey,
    platform,
    scope,
    searchResults,
    sort,
    review,
  ]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: 更换列表条件后重置滚动加载计数。
  useEffect(() => {
    setVisibleCount(viralInitialCount);
  }, [platform, scope, sort, keyword]);

  const current = review ? shown.slice(0, visibleCount) : shown;

  // 浏览列表直接展示 current；缓存 hook 喂实际展示的列表（§6.2 翻页即缓存）。
  const gridVideos = current;
  // 归档未就绪的条目由这里补一条合成状态，否则覆盖不到（Rust 侧压根没入队）。
  const cacheFallback = useViralAutoCache(gridVideos);
  // 卡片角标/进度条的数据源；只喂完整的平台+ID 对，避免半条记录产生 ":xxx" 这类废键。
  const cacheProgress = useViralCacheProgress(
    gridVideos.flatMap((video) =>
      video.platformKey && video.nativeId
        ? [{ platform: video.platformKey, videoId: video.nativeId }]
        : [],
    ),
  );
  const cacheProgressFor = (video: StudioVideo) => {
    if (!video.platformKey || !video.nativeId) return undefined;
    const key = viralCacheKey(video.platformKey, video.nativeId);
    // 真实进度优先：同一条视频重试成功后，合成状态自动让位。
    return cacheProgress.get(key) ?? cacheFallback.get(key);
  };

  // 本地缓存回收（D5）的保留集：非首页条目（素材、搜索结果、详情注入）不进爆款
  // 网格，但同样在用本地缓存，回收时必须排除。首页条目以每次下发的结果为准，因此
  // 这里不看它们——被删除的条目下次刷新就不再下发，正好落进回收范围。
  const knownCacheKeys = useMemo(() => {
    const byPlatform = new Map<
      string,
      { platform: string; videoId: string }[]
    >();
    for (const video of data.videos) {
      if (!video.platformKey || !video.nativeId) continue;
      if (video.homepageFeatured === true) continue;
      const keys = byPlatform.get(video.platformKey) ?? [];
      keys.push({ platform: video.platformKey, videoId: video.nativeId });
      byPlatform.set(video.platformKey, keys);
    }
    return byPlatform;
  }, [data.videos]);
  // 列表刷新的回调里要用最新一份，但不能因此把 data 放进 effect 依赖（会连环重拉）。
  const knownCacheKeysRef = useRef(knownCacheKeys);
  knownCacheKeysRef.current = knownCacheKeys;

  // 每完成一次缓存就把缓存压回上限内（§13-1）。以「本页已缓存条数」为触发条件，
  // 避免每条进度事件都去扫一遍缓存目录。
  const cachedOnPage = useMemo(
    () =>
      [...cacheProgress.values()].filter((item) => item.state === "cached")
        .length,
    [cacheProgress],
  );
  useEffect(() => {
    if (!cacheAvailable() || cachedOnPage === 0) return;
    // 收藏条目受保护、不参与淘汰。viralIdentity 形如 "platform:nativeId"，
    // platform 本身不含冒号，故按第一个冒号切分（nativeId 可能含冒号）。
    const protectedKeys = [...favoriteKeys].flatMap((identity) => {
      const separator = identity.indexOf(":");
      return separator > 0
        ? [
            {
              platform: identity.slice(0, separator),
              videoId: identity.slice(separator + 1),
            },
          ]
        : [];
    });
    void enforceViralCacheLimit(protectedKeys).catch(() => {
      // 清理失败不该影响浏览，下一次缓存完成时会再试。
    });
  }, [cachedOnPage, favoriteKeys]);

  useEffect(() => {
    void accountId;
    setFavoriteKeys(new Set());
  }, [accountId]);

  useEffect(() => {
    if (review || scope !== "all") return;
    const requestContext = renderedPaginationContext;
    const requestId = ++listRequestRef.current;
    const requestReloadRevision = listReloadRevision;
    loadingMoreRef.current = false;
    setLoadingMore(false);
    let cancelled = false;
    setListError(undefined);
    setRefreshStatus(undefined);
    setListLoading(true);
    setNextCursor(undefined);
    setHasMore(false);
    void listViralVideos(platformKey, sortKey, {
      limit: viralPageSize,
      ...(keyword ? { keyword } : {}),
    })
      .then((result) => {
        if (
          cancelled ||
          requestId !== listRequestRef.current ||
          requestReloadRevision !== listReloadRevisionRef.current ||
          requestContext !== activePaginationContextRef.current ||
          paginationContextKey !== paginationContextKeyRef.current
        )
          return;
        const incoming = result.items.map(studioVideoFromViral);
        if (keyword)
          setSearchResults({
            key: paginationContextKey,
            ids: new Set(incoming.map((video) => video.id)),
          });
        const serverTime = result.serverTime
          ? Date.parse(result.serverTime)
          : NaN;
        const offset = Number.isFinite(serverTime)
          ? Date.now() - serverTime
          : 0;
        setHomepageClockOffset(offset);
        setHomepageNow(Date.now() - offset);
        setNextHomepageChange(result.nextChangeAt ?? null);
        const confirmedNextCursor = result.nextCursor ?? undefined;
        const confirmedHasMore = Boolean(result.hasMore && result.nextCursor);
        confirmedPaginationContextRef.current = requestContext;
        paginationSnapshotsRef.current.set(paginationContextKey, {
          nextCursor: confirmedNextCursor,
          hasMore: confirmedHasMore,
        });
        setNextCursor(confirmedNextCursor);
        setHasMore(confirmedHasMore);
        setRefreshStatus(
          result.refreshing
            ? "正在采集爆款视频，当前先展示已缓存内容…"
            : result.refreshError
              ? result.refreshError
              : result.stale
                ? "当前展示缓存内容，等待下次刷新。"
                : undefined,
        );
        setFavoriteKeys(
          new Set(
            result.items
              .filter((item) => item.isFavorite)
              .map((item) => `${item.platform}:${item.videoId}`),
          ),
        );
        setAvailabilityByKey(
          new Map(
            result.items.map((item) => [
              `${item.platform}:${item.videoId}`,
              item.availability,
            ]),
          ),
        );
        const incomingIds = new Set(incoming.map((video) => video.id));
        updateData((currentData) => ({
          ...currentData,
          videos: [
            ...currentData.videos.filter((video) =>
              keyword
                ? !incomingIds.has(video.id)
                : video.platformKey !== platformKey,
            ),
            ...incoming,
          ],
        }));
        // 删除与下架只有服务端看得见（条目只是不再出现在下发结果里），所以每次
        // 列表刷新后把本地多余的缓存交给服务端判定再回收（D5）。保留集 = 本次仍
        // 可用的条目 + 收藏 + 已知的非首页条目；下架的条目已经播不了，不保留。
        if (!keyword)
          void reclaimViralCache(platformKey, [
            ...result.items
              .filter(
                (item) => item.availability === "available" || item.isFavorite,
              )
              .map((item) => ({
                platform: item.platform,
                videoId: item.videoId,
              })),
            ...(knownCacheKeysRef.current.get(platformKey) ?? []),
          ]);
      })
      .catch(() => {
        if (
          !cancelled &&
          requestId === listRequestRef.current &&
          requestReloadRevision === listReloadRevisionRef.current &&
          requestContext === activePaginationContextRef.current &&
          paginationContextKey === paginationContextKeyRef.current
        ) {
          setListError("视频列表暂时无法更新，已保留当前内容");
        }
      })
      .finally(() => {
        if (
          !cancelled &&
          requestId === listRequestRef.current &&
          requestReloadRevision === listReloadRevisionRef.current &&
          requestContext === activePaginationContextRef.current &&
          paginationContextKey === paginationContextKeyRef.current
        ) {
          setListLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [
    keyword,
    listReloadRevision,
    paginationContextKey,
    platformKey,
    review,
    renderedPaginationContext,
    scope,
    sortKey,
    updateData,
  ]);

  useEffect(() => {
    if (review || scope !== "favorites") return;
    const requestContext = renderedPaginationContext;
    const requestId = ++listRequestRef.current;
    const requestReloadRevision = listReloadRevision;
    loadingMoreRef.current = false;
    setLoadingMore(false);
    let cancelled = false;
    setListError(undefined);
    setListLoading(true);
    setNextCursor(undefined);
    setHasMore(false);
    void listViralFavorites({ platform: platformKey, limit: viralPageSize })
      .then((result) => {
        if (
          cancelled ||
          requestId !== listRequestRef.current ||
          requestReloadRevision !== listReloadRevisionRef.current ||
          requestContext !== activePaginationContextRef.current ||
          paginationContextKey !== paginationContextKeyRef.current
        )
          return;
        const incoming = result.items.map(studioVideoFromViral);
        setHomepageNow(Date.now() - homepageClockOffsetRef.current);
        setFavoriteKeys(
          new Set(
            result.items.map((item) => `${item.platform}:${item.videoId}`),
          ),
        );
        setAvailabilityByKey(
          new Map(
            result.items.map((item) => [
              `${item.platform}:${item.videoId}`,
              item.availability,
            ]),
          ),
        );
        const confirmedNextCursor = result.nextCursor ?? undefined;
        const confirmedHasMore = Boolean(result.hasMore && result.nextCursor);
        confirmedPaginationContextRef.current = requestContext;
        paginationSnapshotsRef.current.set(paginationContextKey, {
          nextCursor: confirmedNextCursor,
          hasMore: confirmedHasMore,
        });
        setNextCursor(confirmedNextCursor);
        setHasMore(confirmedHasMore);
        updateData((currentData) => ({
          ...currentData,
          videos: [
            ...currentData.videos.filter(
              (video) => video.platformKey !== platformKey,
            ),
            ...incoming,
          ],
        }));
        // 删除与下架只有服务端看得见（条目只是不再出现在下发结果里），所以每次
        // 列表刷新后把本地多余的缓存交给服务端判定再回收（D5）。保留集 = 本次仍
        // 可用的条目 + 收藏 + 已知的非首页条目；下架的条目已经播不了，不保留。
        void reclaimViralCache(platformKey, [
          ...result.items
            .filter(
              (item) => item.availability === "available" || item.isFavorite,
            )
            .map((item) => ({
              platform: item.platform,
              videoId: item.videoId,
            })),
          ...(knownCacheKeysRef.current.get(platformKey) ?? []),
        ]);
      })
      .catch(() => {
        if (
          !cancelled &&
          requestId === listRequestRef.current &&
          requestReloadRevision === listReloadRevisionRef.current &&
          requestContext === activePaginationContextRef.current &&
          paginationContextKey === paginationContextKeyRef.current
        ) {
          setListError("收藏列表暂时无法更新");
        }
      })
      .finally(() => {
        if (
          !cancelled &&
          requestId === listRequestRef.current &&
          requestReloadRevision === listReloadRevisionRef.current &&
          requestContext === activePaginationContextRef.current &&
          paginationContextKey === paginationContextKeyRef.current
        ) {
          setListLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [
    listReloadRevision,
    paginationContextKey,
    platformKey,
    review,
    renderedPaginationContext,
    scope,
    updateData,
  ]);

  const loadMore = useCallback(async () => {
    if (review) {
      setVisibleCount((count) => Math.min(count + viralPageSize, shown.length));
      return;
    }
    if (
      !hasMore ||
      !nextCursor ||
      loadingMoreRef.current ||
      confirmedPaginationContextRef.current !== renderedPaginationContext
    )
      return;
    const requestId = listRequestRef.current;
    const requestContextKey = paginationContextKey;
    const requestContext = renderedPaginationContext;
    const isCurrent = () =>
      requestId === listRequestRef.current &&
      requestContext === activePaginationContextRef.current &&
      requestContext === confirmedPaginationContextRef.current &&
      requestContextKey === paginationContextKeyRef.current;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    setListError(undefined);
    try {
      const result =
        scope === "favorites"
          ? await listViralFavorites({
              platform: platformKey,
              limit: viralPageSize,
              cursor: nextCursor,
            })
          : await listViralVideos(platformKey, sortKey, {
              limit: viralPageSize,
              cursor: nextCursor,
              ...(keyword ? { keyword } : {}),
            });
      if (!isCurrent()) return;
      const incoming = result.items.map(studioVideoFromViral);
      if (keyword)
        setSearchResults((current) => ({
          key: paginationContextKey,
          ids: new Set([
            ...(current?.key === paginationContextKey ? current.ids : []),
            ...incoming.map((video) => video.id),
          ]),
        }));
      setHomepageNow(Date.now() - homepageClockOffsetRef.current);
      const confirmedNextCursor = result.nextCursor ?? undefined;
      const confirmedHasMore = Boolean(result.hasMore && result.nextCursor);
      paginationSnapshotsRef.current.set(paginationContextKey, {
        nextCursor: confirmedNextCursor,
        hasMore: confirmedHasMore,
      });
      setNextCursor(confirmedNextCursor);
      setHasMore(confirmedHasMore);
      setFavoriteKeys((currentKeys) => {
        const nextKeys = new Set(currentKeys);
        result.items.forEach((item) => {
          if (scope === "favorites" || item.isFavorite) {
            nextKeys.add(`${item.platform}:${item.videoId}`);
          }
        });
        return nextKeys;
      });
      setAvailabilityByKey((currentAvailability) => {
        const nextAvailability = new Map(currentAvailability);
        result.items.forEach((item) => {
          nextAvailability.set(
            `${item.platform}:${item.videoId}`,
            item.availability,
          );
        });
        return nextAvailability;
      });
      updateData((currentData) => {
        const incomingIds = new Set(incoming.map((video) => video.id));
        return {
          ...currentData,
          videos: [
            ...currentData.videos.filter(
              (video) =>
                video.platformKey !== platformKey || !incomingIds.has(video.id),
            ),
            ...incoming,
          ],
        };
      });
    } catch (error) {
      if (isCurrent()) {
        if (apiErrorCode(error) === "VIRAL_CURSOR_INVALID") {
          paginationSnapshotsRef.current.delete(paginationContextKey);
          setNextCursor(undefined);
          setHasMore(false);
          setListError(undefined);
          setListReloadRevision((revision) => revision + 1);
          return;
        }
        setListError("加载更多失败，请重试");
      }
    } finally {
      if (isCurrent()) {
        loadingMoreRef.current = false;
        setLoadingMore(false);
      }
    }
  }, [
    hasMore,
    keyword,
    nextCursor,
    paginationContextKey,
    platformKey,
    renderedPaginationContext,
    review,
    scope,
    shown.length,
    sortKey,
    updateData,
  ]);

  // 浏览列表在非 review 态直接按 hasMore 无限滚动。
  const canLoadMore = review ? visibleCount < shown.length : hasMore;
  useEffect(() => {
    const node = sentinelRef.current;
    if (!node || !canLoadMore) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) void loadMore();
      },
      { rootMargin: "240px 0px" },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [canLoadMore, loadMore]);

  const platformTabs = (["抖音", "视频号", "小红书"] as const).map((item) => ({
    id: item,
    label: `${item} ${
      review
        ? item === "抖音"
          ? 20
          : 30
        : curated.filter((video) => video.platform === item).length
    }`,
  }));

  return (
    <section className="content-page content-viral">
      <header className="content-title">
        <div>
          <h1>爆款视频</h1>
          <p>乡墅灵感，持续发现</p>
        </div>
      </header>
      <div className="content-viral-toolbar">
        <div
          className="content-platform-tabs"
          role="tablist"
          aria-label="内容范围"
        >
          <button
            aria-selected={scope === "all"}
            className={scope === "all" ? "is-active" : ""}
            onClick={() => setScope("all")}
            role="tab"
            type="button"
          >
            全部爆款
          </button>
          <button
            aria-selected={scope === "favorites"}
            className={scope === "favorites" ? "is-active" : ""}
            onClick={() => setScope("favorites")}
            role="tab"
            type="button"
          >
            我的收藏
          </button>
        </div>
        <div
          className="content-platform-tabs"
          role="tablist"
          aria-label="视频平台"
        >
          {platformTabs.map((item) => (
            <button
              aria-selected={item.id === platform}
              className={item.id === platform ? "is-active" : ""}
              key={item.id}
              onClick={() => setPlatform(item.id)}
              role="tab"
              type="button"
            >
              <PlatformLogo platform={item.id} /> {item.label}
            </button>
          ))}
        </div>
        <label className="content-sort">
          <span>排序</span>
          <select
            aria-label="排序方式"
            value={sort}
            onChange={(event) =>
              setSort(event.target.value as "热门优先" | "最新")
            }
          >
            <option value="热门优先">热门优先</option>
            <option value="最新">最新</option>
          </select>
        </label>
        {scope === "all" && (
          <form
            className="viral-published-search"
            onSubmit={(event) => {
              event.preventDefault();
              setSubmittedSearch(searchInput.trim());
            }}
          >
            <input
              type="search"
              aria-label="搜索已上架视频"
              placeholder="搜索已上架视频"
              maxLength={100}
              value={searchInput}
              onChange={(event) => {
                setSearchInput(event.target.value);
                if (!event.target.value.trim()) setSubmittedSearch("");
              }}
            />
            <Button type="submit" variant="outline" aria-label="搜索已上架视频">
              搜索
            </Button>
          </form>
        )}
      </div>
      {!review && <ViralCacheUsage revision={cachedOnPage} />}
      {listError && (
        <p className="viral-media-status is-error" role="status">
          {listError}
        </p>
      )}
      {refreshStatus && (
        <p className="viral-media-status" role="status">
          {refreshStatus}
        </p>
      )}
      {listLoading && (
        <p className="viral-media-status" role="status">
          正在读取爆款视频…
        </p>
      )}
      {gridVideos.length ? (
        <section className="content-video-grid content-video-grid-viral">
          {gridVideos.map((video) => (
            <ViralCard
              key={video.id}
              video={video}
              active={activeVideoId === video.id}
              onActivate={() => setActiveVideoId(video.id)}
              savedFromServer={
                review ? undefined : favoriteKeys.has(viralIdentity(video))
              }
              onFavoriteChange={(saved) =>
                setFavoriteKeys((currentKeys) => {
                  const nextKeys = new Set(currentKeys);
                  const key = viralIdentity(video);
                  if (saved) nextKeys.add(key);
                  else nextKeys.delete(key);
                  return nextKeys;
                })
              }
              availability={availabilityByKey.get(viralIdentity(video))}
              cacheProgress={cacheProgressFor(video)}
            />
          ))}
        </section>
      ) : (
        (!keyword || !listLoading) && (
          <Empty
            title={
              keyword
                ? "没有匹配的已上架视频"
                : scope === "favorites"
                  ? "暂无收藏视频"
                  : "暂无爆款视频"
            }
            description={
              keyword
                ? "试试其他标题、作者或话题关键词。"
                : scope === "favorites"
                  ? "收藏爆款视频后，可以在这里统一查看。"
                  : refreshStatus
                    ? refreshStatus
                    : "暂无已发布且可用的爆款视频，发布后自动展示。"
            }
          />
        )
      )}
      {canLoadMore && (
        <button
          type="button"
          className="viral-reveal-sentinel"
          ref={sentinelRef}
          disabled={loadingMore}
          onClick={() => void loadMore()}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              void loadMore();
            }
          }}
        >
          {loadingMore
            ? "正在加载…"
            : review
              ? "上拉加载更多…"
              : "加载更多视频"}
        </button>
      )}
    </section>
  );
}

type ViralImportState = {
  status: "idle" | "loading" | "ready" | "error";
  message?: string;
};

function useViralImport(sourceId?: string, accountId = "anonymous") {
  const [state, setState] = useState<ViralImportState>({ status: "idle" });
  const requestRef = useRef(0);
  const sourceRef = useRef(sourceId);
  const accountRef = useRef(accountId);
  const idempotencyKeysRef = useRef(new Map<string, string>());
  // 详情返回后视频 ID 可能改变，按钮首次可点击前必须切换归属并失效旧请求。
  useLayoutEffect(() => {
    sourceRef.current = sourceId;
    accountRef.current = accountId;
    setState({ status: "idle" });
    return () => {
      requestRef.current += 1;
    };
  }, [sourceId, accountId]);

  const waitForCompletion = async (
    initial: ViralImportTask,
    request: number,
  ) => {
    let task = initial;
    for (let attempt = 0; attempt < 120; attempt += 1) {
      if (request !== requestRef.current) return undefined;
      if (task.status === "SUCCEEDED" || task.status === "FAILED") return task;
      const taskId = task.taskId ?? task.id;
      if (!taskId) throw new Error("导入任务缺少任务 ID");
      await new Promise<void>((resolve) => window.setTimeout(resolve, 1_000));
      if (request !== requestRef.current) return undefined;
      task = await getViralImportTask(taskId);
    }
    if (request !== requestRef.current) return undefined;
    if (task.status === "SUCCEEDED" || task.status === "FAILED") return task;
    throw new ViralImportPollingTimeoutError(
      VIRAL_IMPORT_POLLING_TIMEOUT_MESSAGE,
    );
  };

  return {
    importState: state,
    start: async (
      video: ReplicaSource,
      purpose: ViralImportPurpose,
      onReady?: (task: ViralImportTask) => void,
    ) => {
      if (video.id !== sourceRef.current || accountId !== accountRef.current)
        return;
      if (!video.platformKey || !video.nativeId) {
        setState({ status: "error", message: "该视频缺少可导入的平台标识" });
        return;
      }
      const request = ++requestRef.current;
      const actionKey = `${video.platformKey}:${video.nativeId}:${purpose}`;
      const memoryKey = `${accountId}:${actionKey}`;
      const idempotencyKey =
        idempotencyKeysRef.current.get(memoryKey) ??
        viralImportIdempotencyKey(accountId, actionKey);
      idempotencyKeysRef.current.set(memoryKey, idempotencyKey);
      const clearKey = () => {
        idempotencyKeysRef.current.delete(memoryKey);
        clearViralImportIdempotencyKey(accountId, actionKey, idempotencyKey);
      };
      setState({ status: "loading", message: "正在导入参考素材…" });
      try {
        const created = await createViralImportTask(
          video.platformKey,
          video.nativeId,
          purpose,
          idempotencyKey,
        );
        const completed = await waitForCompletion(created, request);
        if (!completed || request !== requestRef.current) return;
        if (completed.status === "FAILED") {
          if (completed.retryable === false) clearKey();
          throw new Error(
            completed.errorMessage ||
              completed.error ||
              completed.message ||
              "导入任务执行失败",
          );
        }
        if (!completed.projectId || !completed.sourceAssetId) {
          clearKey();
          throw new Error("导入任务缺少项目或素材结果");
        }
        if (purpose === "copy" && !completed.canTranscribe) {
          clearKey();
          throw new Error("该来源暂不支持提取文案");
        }
        if (purpose === "replica" && !completed.canAnalyze) {
          clearKey();
          throw new Error("该来源暂不支持视频复刻");
        }
        setState({ status: "ready", message: "参考素材已导入" });
        onReady?.(completed);
        return completed;
      } catch (error) {
        if (request !== requestRef.current) return;
        if (shouldClearViralImportIdempotencyKey(error)) clearKey();
        setState({
          status: "error",
          message: error instanceof Error ? error.message : "导入任务失败",
        });
      }
    },
  };
}

export function AdaptiveReplicaControl({
  video,
  uploadedSource,
  presentation = "default",
  secondaryAction,
}: {
  video: ReplicaSource;
  uploadedSource?: {
    projectId: string;
    assetId: string;
    sourceFilename?: string;
  };
  presentation?: "default" | "detail";
  secondaryAction?: ReactNode;
}) {
  const { state, user, patchState, notify } = useStudio();
  const [guide, setGuide] = useState<"first" | "manual" | null>(null);
  const [requested, setRequested] = useState(false);
  const { start, importState } = useViralImport(video.id, user.id);
  const duration = video.durationMs;
  const supported =
    typeof duration === "number" &&
    Number.isFinite(duration) &&
    duration >= 4_000;
  const canStart =
    supported &&
    Boolean(uploadedSource || (video.platformKey && video.nativeId));
  const guideRequest = useRef<{ accountId: string; videoId: string } | null>(
    null,
  );
  useEffect(() => {
    const accountId = user.id;
    const videoId = video.id;
    return () => {
      const pending = guideRequest.current;
      if (
        pending &&
        pending.accountId === accountId &&
        pending.videoId === videoId
      ) {
        guideRequest.current = null;
      }
    };
  }, [user.id, video.id]);

  const onRequest = useCallback(() => {
    if (!canStart) {
      notify("视频时长未知、不足 4 秒或缺少来源信息；可手动提取文案。");
      return;
    }
    if (guideRequest.current) return;
    const request = { accountId: user.id, videoId: video.id };
    guideRequest.current = request;
    void shouldShowReplicaGuide(user.id).then((show) => {
      if (guideRequest.current !== request) return;
      guideRequest.current = null;
      if (show) setGuide("first");
      else setRequested(true);
    });
  }, [canStart, notify, user.id, video.id]);

  const consumedIntent = useRef(false);
  useEffect(() => {
    if (uploadedSource) return;
    if (!state.viralReplicateIntent) {
      consumedIntent.current = false;
      return;
    }
    if (consumedIntent.current) return;
    consumedIntent.current = true;
    patchState({ viralReplicateIntent: false });
    onRequest();
  }, [state.viralReplicateIntent, patchState, onRequest, uploadedSource]);

  return (
    <>
      {canStart &&
        (duration > 30_000 ? (
          <OralReplicaControl
            video={video}
            presentation={presentation}
            secondaryAction={secondaryAction}
            requested={requested}
            onRequest={onRequest}
            onHandled={() => setRequested(false)}
            importVideo={() =>
              uploadedSource
                ? Promise.resolve({
                    projectId: uploadedSource.projectId,
                    sourceAssetId: uploadedSource.assetId,
                  })
                : start(video, "copy")
            }
            importError={
              importState.status === "error" ? importState.message : undefined
            }
          />
        ) : (
          <ReplicaPipelineControl
            key={`${user.id}:${video.id}`}
            video={video}
            presentation={presentation}
            secondaryAction={secondaryAction}
            uploadedSource={uploadedSource}
            requested={requested}
            onRequest={onRequest}
            onHandled={() => setRequested(false)}
          />
        ))}
      {presentation === "detail" && !canStart && (
        <p className="viral-media-status" role="status">
          视频时长未知、不足 4 秒或缺少来源信息，可先提取文案。
        </p>
      )}
      {presentation !== "detail" && (
        <Button
          variant="quiet"
          onClick={() => {
            openReplicaGuideManually(user.id);
            setGuide("manual");
          }}
        >
          使用教程
        </Button>
      )}
      {guide && (
        <AdaptiveReplicaGuide
          onClose={() => setGuide(null)}
          onComplete={() => {
            if (guide === "first") setRequested(true);
            setGuide(null);
          }}
        />
      )}
    </>
  );
}

export function ViralDetailPage() {
  const {
    data,
    state,
    user,
    review,
    navigate,
    notify,
    patchDraft,
    patchState,
    updateData,
    extractScriptFromUpload,
  } = useStudio();
  const accountId = user.id;
  const [guideOpen, setGuideOpen] = useState(false);
  const selectedVideo = state.selectedVideoId
    ? data.videos.find((item) => item.id === state.selectedVideoId)
    : undefined;
  const [remoteDetail, setRemoteDetail] = useState<{
    accountId: string;
    video: StudioVideo;
  }>();
  const remoteVideo =
    remoteDetail && remoteDetail.accountId === accountId
      ? remoteDetail.video
      : undefined;
  const [detailStatus, setDetailStatus] = useState<
    "idle" | "loading" | "error"
  >("idle");
  const [detailAvailability, setDetailAvailability] = useState<
    ViralVideoItem["availability"]
  >(review ? "available" : "unavailable");
  const [detailFavorite, setDetailFavorite] = useState<boolean>();
  // 查看详情免费（2026-10-13 拍板）：进入详情读一次服务端权威数据（含互动统计），
  // 不再展示计费回执；失败时只透传原因。
  const [detailError, setDetailError] = useState<string>();
  const detailAccountRef = useRef(accountId);
  const detailRequestRef = useRef(0);
  detailAccountRef.current = accountId;
  const detailParams = useMemo(viralDetailParams, []);
  const targetPlatform = selectedVideo?.platformKey ?? detailParams?.platform;
  const targetVideoId = selectedVideo?.nativeId ?? detailParams?.videoId;
  const video = remoteVideo ?? selectedVideo;
  const { importState, start } = useViralImport(video?.id, accountId);
  const latestCopy = useCopyExtractionTask(
    accountId,
    !review && targetPlatform && targetVideoId
      ? { platform: targetPlatform, videoId: targetVideoId }
      : undefined,
  );
  const copyPrice = useCopyQuote(
    accountId,
    "asr",
    !review && video?.durationMs && video.durationMs > 0
      ? video.durationMs / 1000
      : undefined,
  );

  useEffect(() => {
    setRemoteDetail(undefined);
    setDetailFavorite(undefined);
    setDetailAvailability(review ? "available" : "unavailable");
    setDetailError(undefined);
    if (review || !targetPlatform || !targetVideoId) {
      setDetailStatus("idle");
      return;
    }
    const requestAccountId = accountId;
    const requestId = ++detailRequestRef.current;
    const isCurrent = () =>
      detailAccountRef.current === requestAccountId &&
      detailRequestRef.current === requestId;
    setDetailStatus("loading");
    void openViralVideoDetail(targetPlatform, targetVideoId)
      .then(({ item }) => {
        if (!isCurrent()) return;
        const restored = studioVideoFromViral(item);
        setDetailAvailability(item.availability ?? "available");
        setDetailFavorite(Boolean(item.isFavorite));
        setRemoteDetail({ accountId: requestAccountId, video: restored });
        setDetailStatus("idle");
        updateData((current) => ({
          ...current,
          videos: [
            ...current.videos.filter(
              (candidate) => candidate.id !== restored.id,
            ),
            restored,
          ],
        }));
      })
      .catch((cause) => {
        if (!isCurrent()) return;
        setDetailStatus("error");
        setDetailAvailability("unavailable");
        setDetailError(
          cause instanceof Error ? cause.message : "查看详情失败，请重试。",
        );
      });
    return () => {
      if (detailRequestRef.current === requestId) detailRequestRef.current += 1;
    };
  }, [targetPlatform, targetVideoId, review, updateData, accountId]);

  useEffect(() => {
    if (video) persistViralDetailUrl(video);
  }, [video]);

  // 互动数据随免费详情响应下发，客户页面不触发源站补采。
  const { playback, play, retry, markFailed } = useViralPlayback(video);
  const transcriptSection = useRef<HTMLElement>(null);
  // 卡片只定位到提取区，用户能在提交前看到本次费用或已有结果。
  useEffect(() => {
    if (
      !state.viralExtractIntent ||
      !video ||
      detailStatus !== "idle" ||
      detailAvailability !== "available"
    )
      return;
    patchState({ viralExtractIntent: false });
    transcriptSection.current?.focus();
  }, [
    state.viralExtractIntent,
    video,
    patchState,
    detailStatus,
    detailAvailability,
  ]);

  if (!video && detailStatus === "loading") {
    return (
      <section className="content-page">
        <p className="viral-media-status" role="status">
          正在读取视频详情…
        </p>
      </section>
    );
  }
  if (!video)
    return (
      <section className="content-page">
        <Empty
          title={detailStatus === "error" ? "视频暂不可用" : "暂未选择参考视频"}
          description={
            detailStatus === "error"
              ? "该视频可能已下架或暂时无法读取。"
              : "请返回爆款视频列表选择一条内容。"
          }
          action={
            <Button variant="primary" onClick={() => navigate("viral")}>
              返回爆款视频
            </Button>
          }
        />
      </section>
    );
  const published =
    video.publishedDisplay ??
    (video.publishedAt
      ? new Date(video.publishedAt * 1000).toLocaleDateString("zh-CN")
      : "—");
  const openCopy = (projectId: string, assetId: string) => {
    patchDraft(
      {
        projectId,
        sourceId: assetId,
        sourceAssetId: assetId,
        copyExtractionSource: viralCopySource(
          video,
          state.returnTo === "workbench" ? "workbench" : "viral",
        ),
      },
      { persistNow: true },
    );
  };
  const requestExtract = (restart = false, existing?: ScriptFromAudioTask) => {
    if (existing) {
      openCopy(existing.project_id, existing.source_asset_id);
      extractScriptFromUpload(
        existing.project_id,
        existing.source_asset_id,
        undefined,
        { task: existing },
      );
      return;
    }
    void start(video, "copy", (task) => {
      if (!task.canTranscribe || !task.projectId || !task.sourceAssetId) {
        notify("该来源暂不支持提取文案");
        return;
      }
      openCopy(task.projectId, task.sourceAssetId);
      if (restart) {
        extractScriptFromUpload(task.projectId, task.sourceAssetId, undefined, {
          restart,
        });
      } else {
        extractScriptFromUpload(task.projectId, task.sourceAssetId);
      }
    });
  };
  // 复刻方向只适用于 4–30s 的爆款；与服务端参考视频校验保持一致。
  // 时长未知或超限时隐藏入口，视频仍可走「提取文案→口播数字人」方向。
  const canReplicate =
    typeof video.durationMs === "number" &&
    video.durationMs >= 4_000 &&
    video.durationMs <= 30_000;
  const goReplica = (task: ViralImportTask) => {
    if (!task.canAnalyze || !task.projectId || !task.sourceAssetId) {
      notify("该来源暂不支持视频复刻");
      return;
    }
    patchDraft({
      projectId: task.projectId,
      sourceId: task.sourceAssetId,
      sourceAssetId: task.sourceAssetId,
    });
    navigate("replica", {
      selectedVideoId: video.id,
      returnTo: "viral-detail",
    });
  };
  const beginReplicate = () => {
    if (review) {
      notify("审核模式仅演示，不执行导入");
      return;
    }
    void start(video, "replica", goReplica);
  };
  const title =
    video.title.trim() ||
    video.description?.trim().split(/\r?\n/)[0] ||
    "未命名视频";
  const manualAction = canReplicate ? (
    <Button
      disabled={
        importState.status === "loading" || detailAvailability !== "available"
      }
      variant="outline"
      onClick={beginReplicate}
    >
      {importState.status === "loading" ? "导入中…" : "手动复刻"}
    </Button>
  ) : undefined;
  const showAdaptive =
    !review &&
    user.role !== "auditor" &&
    detailStatus === "idle" &&
    detailAvailability === "available" &&
    remoteVideo?.platformKey === targetPlatform &&
    remoteVideo?.nativeId === targetVideoId &&
    remoteVideo;
  return (
    <section className="content-page content-detail">
      <header className="content-detail-heading">
        <Button
          variant="quiet"
          onClick={() => navigate(state.returnTo ?? "viral")}
        >
          ‹ {state.returnTo === "workbench" ? "返回工作台" : "返回爆款列表"}
        </Button>
        <Button
          variant="quiet"
          onClick={() => {
            openReplicaGuideManually(user.id);
            setGuideOpen(true);
          }}
        >
          使用教程
        </Button>
      </header>
      {guideOpen && (
        <AdaptiveReplicaGuide
          onClose={() => setGuideOpen(false)}
          onComplete={() => setGuideOpen(false)}
        />
      )}
      <section className="content-detail-grid content-detail-grid-viral">
        <div className="content-player content-player-viral">
          {playback.status === "playing" ? (
            <VideoPreview
              autoPlay
              controls
              playsInline
              src={playback.src}
              poster={video.poster}
              title={video.title}
              onError={markFailed}
            />
          ) : (
            <button
              type="button"
              className="content-player-viral-trigger"
              onClick={playback.status === "error" ? retry : play}
              aria-label={`${playback.status === "error" ? "重试播放" : "播放"} ${video.title}`}
              disabled={playback.status === "loading"}
            >
              <ViralPoster video={video} />
              {playback.status === "loading" ? (
                <span className="viral-card-loading">素材准备中…</span>
              ) : playback.status === "error" ? (
                <span className="viral-card-loading" role="status">
                  {playback.message}
                </span>
              ) : (
                <span className="content-player-viral-play">▶ 播放</span>
              )}
            </button>
          )}
          <span className="viral-card-duration">{video.duration}</span>
        </div>
        <article className="content-detail-info">
          <div className="viral-detail-title-row">
            <h1 title={title}>{title}</h1>
            <ViralFavoriteButton
              video={video}
              savedFromServer={review ? undefined : detailFavorite}
              onSavedChange={setDetailFavorite}
            />
          </div>
          <div className="content-detail-author">
            {video.authorAvatar ? (
              <img alt="" src={video.authorAvatar} />
            ) : (
              <i>{(video.author || "无").slice(0, 1)}</i>
            )}
            <div>
              <strong>
                {video.author}
                {video.verified && <em title="认证作者">✓</em>}
              </strong>
              <div className="viral-detail-source">
                <span>
                  <PlatformLogo platform={video.platform} /> {video.platform} ·{" "}
                  {video.category || "推荐"}
                  {video.hasPlayableAudio ? " · 有原声" : ""}
                </span>
                <span>发布 {published}</span>
                <span>时长 {video.duration}</span>
              </div>
            </div>
          </div>
          <ViralDescription key={viralIdentity(video)} video={video} />
          <ViralStatsRow video={video} detail />
          {detailError && (
            <p className="viral-media-status is-error" role="status">
              {detailError}
            </p>
          )}
          {detailAvailability !== "available" && (
            <p className="viral-media-status is-error" role="status">
              该视频已不可用，暂不能导入创作。
            </p>
          )}
          {importState.status !== "idle" && (
            <p
              className={`viral-media-status is-${importState.status}`}
              role="status"
            >
              {importState.message}
            </p>
          )}
          <section
            className="viral-detail-transcript"
            aria-label="视频口播文案"
            tabIndex={-1}
            ref={transcriptSection}
          >
            <div>
              <h2>视频口播文案</h2>
              <p className="copy-extraction-cost">
                {latestCopy?.status === "SUCCEEDED"
                  ? "已有提取文案，查看无需再次扣费。"
                  : copyQuoteText(copyPrice?.credits)}
              </p>
            </div>
            <div className="copy-extraction-actions">
              <CopyExtractionAction
                disabled={
                  importState.status === "loading" ||
                  (detailAvailability !== "available" &&
                    (!latestCopy || latestCopy.status === "FAILED"))
                }
                restartDisabled={
                  importState.status === "loading" ||
                  detailAvailability !== "available"
                }
                task={latestCopy}
                quote={copyPrice?.credits}
                onSelect={requestExtract}
              />
            </div>
          </section>
          <section className="viral-detail-create" aria-label="开始复刻">
            <h2>开始复刻</h2>
            {showAdaptive ? (
              <AdaptiveReplicaControl
                key={`${user.id}:${viralIdentity(video)}`}
                video={video}
                presentation="detail"
                secondaryAction={manualAction}
              />
            ) : (
              (manualAction ?? (
                <p className="viral-media-status" role="status">
                  {detailStatus === "loading"
                    ? "正在读取复刻信息…"
                    : review
                      ? "登录后可选择人物并开始复刻。"
                      : "当前视频暂不可复刻。"}
                </p>
              ))
            )}
          </section>
        </article>
      </section>
    </section>
  );
}

// --- 平台培训素材库（IA 改版第 5 项）-------------------------------------------
// 素材库从「用户自传素材」整体替换为后台统一上传的培训/视频素材（产品拍板
// 彻底替换，2026-11-01）。页面只读：仅浏览与在线预览——下载功能已下线
// （2026-12-11 拍板：卡片底部预览/下载按钮行与预览弹窗「下载文件」一并移除，
// 预览统一通过点击封面打开）；没有上传/整理入口。用户自传链路（参考视频、
// 人物图、发布封面）不经此页，仍走各自创作页。
// 封面：上传时服务端已自动生成（视频抽帧/图片复用原文件），列表页按当前页
// 批量签发封面直链直接渲染；无封面的素材回退类型占位图标。

const TRAINING_TABS: Array<{ id: string; label: string }> = [
  { id: "", label: "全部" },
  { id: "video", label: "视频" },
  { id: "audio", label: "音频" },
  { id: "image", label: "图片" },
  { id: "doc", label: "文档" },
];
const TRAINING_PAGE_SIZE = 24;
// 每次打开弹层允许的自动续播次数。直链 2 小时而最长课 89 分钟，正常用不到上限；
// 封顶是为了坏文件（播几秒就确定性出错）不会「出错→续播→重播→再出错」无限续签。
const MAX_AUTO_RESUME_PER_OPEN = 3;
// 骨架屏占位卡数量：静态键名数组，避免数组索引 key（biome noArrayIndexKey）。
const SKELETON_KEYS = ["s1", "s2", "s3", "s4", "s5", "s6"];
function formatMaterialSizeBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024)
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function isOfficeDoc(item: TrainingMaterialPublicItem): boolean {
  return [".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"].includes(
    item.file_suffix,
  );
}

export function MaterialsPage() {
  const { notify } = useStudio();
  const [tab, setTab] = useState("");
  const [tags, setTags] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  // 全量素材元数据（当前标签筛选维度）：素材库是运营上传的小体量只读列表，
  // 全量在手才能做类型计数、站内搜索与纯前端分页，不必为计数加服务端 facet。
  const [library, setLibrary] = useState<TrainingMaterialPublicItem[]>([]);
  const loadRevision = useRef(0);
  const [tagFacet, setTagFacet] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  // 预览地址按需签发（短时效防盗链直链，有效期由服务端统一定义），会话内已签
  // 的复用；弹层内取链，直链过期由媒体 error 事件触发重签并从断点续播。
  const [previewUrls, setPreviewUrls] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState("");
  // 弹层媒体加载失败的记录：只有失败的弹层才显示「重试」，正常卡不暴露
  // 「重新加载」这类实现细节词汇（MATERIAL-UX P0，2026-11-15）。
  const [failedIds, setFailedIds] = useState<string[]>([]);
  const renewedMedia = useRef(new Set<string>());
  // 播放中途断流（直链过期）的续播位置：播到一半才出现的 error 记下位置，
  // 重签后回到原位继续。长课配上久开不关的桌面端，同一条会多次过期。
  const lastPlaybackPosition = useRef(0);
  const resumePlayback = useRef<{ id: string; seconds: number } | null>(null);
  // 已做续播定位、但播放位置尚未越过续播点：这期间再出错不算过期，否则坏文件
  // 会在新地址上「出错→续签→定位→再出错」无上限循环。
  const resumeAttempted = useRef<{ id: string; seconds: number } | null>(null);
  const autoResumeCount = useRef(0);
  const [previewItem, setPreviewItem] =
    useState<TrainingMaterialPublicItem | null>(null);
  // 卡片封面直链：列表加载后按当前页批量签发（服务端单批 ≤100），会话内
  // 复用；img error 视为直链过期，单次重签后仍失败则回退占位图标。
  const [coverUrls, setCoverUrls] = useState<Record<string, string>>({});
  const [coverFailedIds, setCoverFailedIds] = useState<string[]>([]);
  const coverRenewed = useRef(new Set<string>());
  const coverRequestInFlight = useRef(false);

  const load = useCallback(async (tagFilter: string[]) => {
    const revision = ++loadRevision.current;
    const current = () => revision === loadRevision.current;
    try {
      setLoading(true);
      setError("");
      // 后端分页大小为 100；读取当前筛选条件下的全部页，避免尾部素材在搜索中消失。
      const first = await listTrainingMaterials({
        tags: tagFilter.length ? tagFilter : undefined,
        page: 1,
        pageSize: 100,
      });
      if (!current()) return;
      const collected = [...first.items];
      const pages = Math.ceil(first.total / 100);
      for (let next = 2; next <= pages; next += 1) {
        const part = await listTrainingMaterials({
          tags: tagFilter.length ? tagFilter : undefined,
          page: next,
          pageSize: 100,
        });
        if (!current()) return;
        collected.push(...part.items);
      }
      setLibrary(collected);
      setTagFacet(first.tag_facet);
    } catch (cause) {
      if (current())
        setError(cause instanceof Error ? cause.message : "读取培训素材失败");
    } finally {
      if (current()) setLoading(false);
    }
  }, []);

  // 换账号时按 key 重挂载由调用方保证（与旧页同语义）；标签变化时重拉全量。
  useEffect(() => {
    void load(tags);
    setPage(1);
    return () => {
      loadRevision.current += 1;
    };
  }, [load, tags]);

  async function ensurePreviewUrl(
    item: TrainingMaterialPublicItem,
    forceRefresh = false,
  ): Promise<string | null> {
    const cached = previewUrls[item.id];
    if (cached && !forceRefresh) return cached;
    try {
      setBusyId(item.id);
      const url = await trainingMaterialDownloadUrl(item.id, "preview");
      setPreviewUrls((current) => ({ ...current, [item.id]: url }));
      return url;
    } catch (cause) {
      notify(cause instanceof Error ? cause.message : "获取预览地址失败");
      return null;
    } finally {
      setBusyId("");
    }
  }

  // 媒体 error 分两种来由，都必须有界。从未播起来的失败多半是地址不可用：
  // 重签一次，再失败就交给人（显示「重试」）。播到一半才断的是直链过期：记下
  // 播放位置，重签后回到原位续播；每次打开弹层的自动续播次数有上限，用完后
  // 同样走有界分支。
  async function resignOnMediaError(
    item: TrainingMaterialPublicItem,
    position = 0,
  ) {
    if (busyId === item.id) return;
    if (position > 0 && autoResumeCount.current < MAX_AUTO_RESUME_PER_OPEN) {
      autoResumeCount.current += 1;
      resumePlayback.current = { id: item.id, seconds: position };
      renewedMedia.current.delete(item.id);
      setFailedIds((current) => current.filter((id) => id !== item.id));
    } else {
      if (failedIds.includes(item.id)) return;
      if (renewedMedia.current.has(item.id)) {
        setFailedIds((current) => [...current, item.id]);
        return;
      }
      renewedMedia.current.add(item.id);
    }
    const url = await ensurePreviewUrl(item, true);
    if (!url) setFailedIds((current) => [...current, item.id]);
  }

  function trackPlaybackPosition(event: SyntheticEvent<HTMLMediaElement>) {
    const element = event.currentTarget;
    const attempt = resumeAttempted.current;
    // 续播定位一完成浏览器就会派发一次 timeupdate（位置停在续播点、尚未向前
    // 播），这不算真实播放进度。要等播放位置真的越过续播点，下一次过期才允许
    // 再次续播。
    if (attempt && element.currentTime <= attempt.seconds + 0.5) return;
    resumeAttempted.current = null;
    lastPlaybackPosition.current = element.currentTime;
  }

  function handlePreviewMediaError(
    event: SyntheticEvent<HTMLMediaElement>,
    item: TrainingMaterialPublicItem,
  ) {
    const element = event.currentTarget;
    const relinkPending = resumeAttempted.current?.id === item.id;
    // 位置为 0 有两种来由：浏览器报错后把它归零了（回退到播放期间记录的
    // 位置），或用户正把进度条拖回开头（目标位置就是 0，照此续播）。
    const position = relinkPending
      ? 0
      : element.currentTime ||
        (element.seeking ? 0 : lastPlaybackPosition.current);
    // 只消费一次：此后若没有真实播放进度，再出错就回到有界分支。
    lastPlaybackPosition.current = 0;
    void resignOnMediaError(item, position);
  }

  function resumeAfterRelink(
    event: SyntheticEvent<HTMLMediaElement>,
    item: TrainingMaterialPublicItem,
  ) {
    const pending = resumePlayback.current;
    // 新的一次加载：上一轮的续播定位不再有效，哪怕这一轮从头播放。
    resumeAttempted.current = null;
    if (!pending || pending.id !== item.id) return;
    resumePlayback.current = null;
    resumeAttempted.current = { id: item.id, seconds: pending.seconds };
    event.currentTarget.currentTime = pending.seconds;
  }

  async function retryPreview(item: TrainingMaterialPublicItem) {
    // 用户主动重试开启新一轮，自动重签每轮仍只允许一次。
    const url = await ensurePreviewUrl(item, true);
    if (!url) return;
    renewedMedia.current.delete(item.id);
    setFailedIds((current) => current.filter((id) => id !== item.id));
    autoResumeCount.current = 0;
  }

  async function openPreview(item: TrainingMaterialPublicItem) {
    // 每次打开从头播放：不沿用上一轮播到一半或等待续播的位置。
    lastPlaybackPosition.current = 0;
    resumePlayback.current = null;
    resumeAttempted.current = null;
    autoResumeCount.current = 0;
    if (isOfficeDoc(item)) {
      setPreviewItem(item);
      return;
    }
    const url = await ensurePreviewUrl(item);
    if (url) setPreviewItem(item);
  }

  // 封面直链过期（img error）：单次重签；仍失败回退占位图标。
  async function resignCover(item: TrainingMaterialPublicItem) {
    if (coverRenewed.current.has(item.id)) {
      setCoverFailedIds((current) =>
        current.includes(item.id) ? current : [...current, item.id],
      );
      return;
    }
    coverRenewed.current.add(item.id);
    try {
      const urls = await trainingMaterialCoverUrls([item.id]);
      const url = urls[item.id];
      if (!url) throw new Error("cover missing");
      setCoverUrls((current) => ({ ...current, [item.id]: url }));
    } catch {
      setCoverFailedIds((current) =>
        current.includes(item.id) ? current : [...current, item.id],
      );
    }
  }

  // 类型页签 + 站内搜索：先按类型（空 tab=全部）再按关键词命中
  // （标题 / 描述 / 标签，大小写不敏感），全量内过滤。
  const keyword = search.trim().toLowerCase();
  const filtered = useMemo(() => {
    const byKind = tab ? library.filter((item) => item.kind === tab) : library;
    if (!keyword) return byKind;
    return byKind.filter(
      (item) =>
        item.title.toLowerCase().includes(keyword) ||
        item.description.toLowerCase().includes(keyword) ||
        item.tags.some((tag) => `#${tag}`.toLowerCase().includes(keyword)),
    );
  }, [library, keyword, tab]);
  const items = filtered.slice(
    (page - 1) * TRAINING_PAGE_SIZE,
    page * TRAINING_PAGE_SIZE,
  );
  const total = filtered.length;
  const totalPages = Math.max(1, Math.ceil(total / TRAINING_PAGE_SIZE));
  const kindCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const item of library) {
      counts[item.kind] = (counts[item.kind] ?? 0) + 1;
    }
    return counts;
  }, [library]);
  const previewUrl = previewItem ? previewUrls[previewItem.id] : undefined;

  // 当前页带封面的素材批量签发直链：一次往返渲染整页封面，不再逐卡请求。
  // 整批失败静默回退占位图标（标记失败避免同批无限重试）；刷新页面重试。
  useEffect(() => {
    if (loading || coverRequestInFlight.current) return;
    const needed = items.filter(
      (item) =>
        item.has_cover &&
        !coverUrls[item.id] &&
        !coverFailedIds.includes(item.id),
    );
    if (needed.length === 0) return;
    coverRequestInFlight.current = true;
    const ids = needed.map((item) => item.id);
    trainingMaterialCoverUrls(ids)
      .then((urls) => {
        setCoverUrls((current) => ({ ...current, ...urls }));
        const missing = ids.filter((id) => !urls[id]);
        if (missing.length > 0) {
          setCoverFailedIds((current) => [
            ...new Set([...current, ...missing]),
          ]);
        }
      })
      .catch(() => {
        setCoverFailedIds((current) => [...new Set([...current, ...ids])]);
      })
      .finally(() => {
        coverRequestInFlight.current = false;
      });
  }, [items, coverUrls, coverFailedIds, loading]);

  return (
    <section className="content-page content-materials">
      <header className="content-title content-material-title">
        <div>
          <h1>素材库</h1>
          <p className="le-sub">平台统一提供的培训课程、示例视频与资料文档。</p>
        </div>
      </header>
      {/* 筛选区收敛为一行下划线页签 + 搜索框（对齐同行素材库的紧凑工具栏，
          不让筛选占据版面）；标签降为小巧胶囊，仅在有标签时出现。 */}
      <div className="content-material-toolbar">
        <div
          className="content-view-switch"
          role="tablist"
          aria-label="素材类型"
        >
          {TRAINING_TABS.map((entry) => {
            // 计数随标签筛选联动（标签变了全量重拉，计数天然联动）；
            // 「全部」= 库内总数。
            const count = entry.id
              ? (kindCounts[entry.id] ?? 0)
              : library.length;
            return (
              <button
                key={entry.id || "all"}
                type="button"
                role="tab"
                aria-selected={tab === entry.id}
                className={tab === entry.id ? "is-active" : undefined}
                onClick={() => {
                  setTab(entry.id);
                  setPage(1);
                }}
              >
                {entry.label}
                <small>{count}</small>
              </button>
            );
          })}
        </div>
        <input
          aria-label="搜索素材"
          className="content-material-search"
          onChange={(event) => {
            setSearch(event.target.value);
            setPage(1);
          }}
          placeholder="搜索标题、描述、标签"
          type="search"
          value={search}
        />
        {!loading ? (
          <span className="content-material-total">共 {total} 个素材</span>
        ) : null}
      </div>
      {tagFacet.length > 0 ? (
        <fieldset
          className="content-material-tags"
          aria-label="按标签筛选"
          style={{ border: 0, padding: 0, margin: 0 }}
        >
          {tagFacet.map((entry) => {
            const active = tags.includes(entry);
            return (
              <button
                key={entry}
                type="button"
                aria-pressed={active}
                className={active ? "is-active" : undefined}
                onClick={() => {
                  setTags((current) =>
                    current.includes(entry)
                      ? current.filter((t) => t !== entry)
                      : [...current, entry],
                  );
                  setPage(1);
                }}
              >
                #{entry}
              </button>
            );
          })}
          {tags.length > 0 ? (
            <button
              type="button"
              aria-label="清除全部标签筛选"
              onClick={() => {
                setTags([]);
                setPage(1);
              }}
            >
              清除标签
            </button>
          ) : null}
        </fieldset>
      ) : null}
      {error ? <p className="le-hint le-hint--error">{error}</p> : null}
      {loading ? (
        // 骨架屏占位（MATERIAL-UX P0）：加载形态与结果一致，不再跳变。
        <div aria-hidden="true" className="content-material-grid">
          {SKELETON_KEYS.map((key) => (
            <div
              className="content-material-card content-material-card--skeleton"
              key={key}
            />
          ))}
        </div>
      ) : items.length === 0 ? (
        keyword ? (
          <Empty
            description="换个关键词，或清除标签筛选后再试。"
            title="没有找到匹配的素材"
          />
        ) : (
          <Empty
            action={
              <Button variant="outline" onClick={() => void load(tags)}>
                刷新
              </Button>
            }
            description="运营上传的培训素材会集中显示在这里。"
            title="暂无素材"
          />
        )
      ) : (
        <div className="content-material-grid">
          {items.map((item) => {
            const coverUrl = coverUrls[item.id];
            return (
              <article
                className="content-material-card"
                data-kind={item.kind}
                key={item.id}
              >
                {/* 预览的唯一入口：点击封面打开弹层（下载已下线，卡片不再
                    有按钮行）。封面是服务端上传时自动生成的直链图。 */}
                <button
                  aria-label={`预览${item.title}`}
                  className="content-material-card__cover"
                  disabled={busyId === item.id}
                  onClick={() => void openPreview(item)}
                  type="button"
                >
                  {coverUrl && !coverFailedIds.includes(item.id) ? (
                    <img
                      alt=""
                      loading="lazy"
                      onError={() => void resignCover(item)}
                      src={coverUrl}
                    />
                  ) : (
                    <span
                      className="content-material-card__placeholder"
                      data-kind={item.kind}
                    >
                      <Icon
                        aria-hidden="true"
                        name={
                          item.kind === "video"
                            ? "video"
                            : item.kind === "audio"
                              ? "audio"
                              : item.kind === "doc"
                                ? "copy"
                                : "image"
                        }
                        size={30}
                      />
                      <small>{item.kind_label}</small>
                    </span>
                  )}
                  {item.kind === "video" &&
                  coverUrl &&
                  !coverFailedIds.includes(item.id) ? (
                    <span
                      aria-hidden="true"
                      className="content-material-card__play"
                    >
                      <Icon name="play" size={16} />
                    </span>
                  ) : null}
                </button>
                <div className="content-material-card__body">
                  <strong>{item.title}</strong>
                  {item.description ? <p>{item.description}</p> : null}
                  <span className="content-material-card__meta">
                    <em data-kind={item.kind}>{item.kind_label}</em>
                    {formatMaterialSizeBytes(item.size_bytes)} ·{" "}
                    {formatTaskTime(item.created_at)}
                  </span>
                </div>
              </article>
            );
          })}
        </div>
      )}
      {previewItem ? (
        <div
          aria-label="素材预览"
          className="content-material-dialog"
          role="dialog"
        >
          <div className="content-material-dialog__panel">
            <header className="content-material-dialog__head">
              <strong>{previewItem.title}</strong>
              <button type="button" onClick={() => setPreviewItem(null)}>
                关闭
              </button>
            </header>
            <div className="content-material-dialog__body">
              {isOfficeDoc(previewItem) ? (
                <p className="le-hint">此格式暂不支持在线预览。</p>
              ) : previewUrl ? (
                previewItem.kind === "video" ? (
                  // biome-ignore lint/a11y/useMediaCaption: 平台培训视频不提供字幕轨。
                  <video
                    autoPlay
                    controls
                    controlsList="nodownload"
                    src={previewUrl}
                    onError={(event) =>
                      handlePreviewMediaError(event, previewItem)
                    }
                    onLoadedMetadata={(event) =>
                      resumeAfterRelink(event, previewItem)
                    }
                    onTimeUpdate={trackPlaybackPosition}
                  />
                ) : previewItem.kind === "audio" ? (
                  // biome-ignore lint/a11y/useMediaCaption: 平台培训音频不提供字幕轨。
                  <audio
                    autoPlay
                    controls
                    controlsList="nodownload"
                    src={previewUrl}
                    onError={(event) =>
                      handlePreviewMediaError(event, previewItem)
                    }
                    onLoadedMetadata={(event) =>
                      resumeAfterRelink(event, previewItem)
                    }
                    onTimeUpdate={trackPlaybackPosition}
                  />
                ) : previewItem.kind === "image" ? (
                  <img
                    alt={`${previewItem.title} 预览`}
                    src={previewUrl}
                    onError={() => void resignOnMediaError(previewItem)}
                  />
                ) : (
                  <iframe
                    src={previewUrl}
                    title={`${previewItem.title} 预览`}
                  />
                )
              ) : (
                <p className="le-hint">正在获取预览地址…</p>
              )}
              {failedIds.includes(previewItem.id) ? (
                <p className="le-hint le-hint--error">
                  预览地址已失效。
                  <button
                    type="button"
                    disabled={busyId === previewItem.id}
                    onClick={() => void retryPreview(previewItem)}
                  >
                    重试
                  </button>
                </p>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}
      {totalPages > 1 ? (
        <nav className="content-pagination" aria-label="培训素材分页">
          <button
            type="button"
            disabled={page <= 1 || loading}
            onClick={() => setPage((current) => Math.max(1, current - 1))}
          >
            上一页
          </button>
          <span>
            {page} / {totalPages}
          </span>
          <button
            type="button"
            disabled={page >= totalPages || loading}
            onClick={() => setPage((current) => current + 1)}
          >
            下一页
          </button>
        </nav>
      ) : null}
    </section>
  );
}

const PUBLISH_PLATFORM_LABELS = ["抖音", "视频号", "快手", "小红书"] as const;
const KUAISHOU_TAG_LIMIT = 3;
const PUBLISH_TABS = [
  ["editor", "编辑发布"],
  ["drafts", "草稿"],
  ["records", "发布记录"],
] as const;
const COVER_TITLE_LIMIT = 500;

type GeneratedCoverPreview = {
  contextKey: string;
  draftId: string;
  videoName: string;
  templateId: string;
  templateTitle: string;
  title: string;
  imageBase64: string;
  appliedAssetId?: string;
};

function formCoverId(
  drafts: StudioPublishDraft[] | undefined,
  assetId: string | undefined,
) {
  return drafts?.find((draft) => draft.assetId === assetId)?.coverId;
}
export function parsePublishDrafts(value: unknown): StudioPublishDraft[] {
  if (!Array.isArray(value) || value.length > 50)
    throw new Error("云端发布草稿格式不正确，请联系支持。");
  return value.map((item) => {
    if (
      !item ||
      typeof item !== "object" ||
      typeof item.id !== "string" ||
      typeof item.assetId !== "string" ||
      typeof item.title !== "string" ||
      typeof item.description !== "string" ||
      typeof item.account !== "string" ||
      !PUBLISH_PLATFORM_LABELS.includes(item.platform) ||
      !Array.isArray(item.tags) ||
      item.tags.some((tag: unknown) => typeof tag !== "string") ||
      (item.coverId !== undefined && typeof item.coverId !== "string") ||
      (item.coverTitleOverride !== undefined &&
        typeof item.coverTitleOverride !== "string") ||
      (item.coverTemplateId !== undefined &&
        typeof item.coverTemplateId !== "string") ||
      (item.appliedCoverGeneration !== undefined &&
        (!item.appliedCoverGeneration ||
          typeof item.appliedCoverGeneration !== "object" ||
          typeof item.appliedCoverGeneration.assetId !== "string" ||
          typeof item.appliedCoverGeneration.templateId !== "string" ||
          typeof item.appliedCoverGeneration.title !== "string")) ||
      (item.scheduledAt !== undefined && typeof item.scheduledAt !== "string")
    )
      throw new Error("云端发布草稿内容不完整，请联系支持。");
    return {
      id: item.id,
      assetId: item.assetId,
      coverId: item.coverId,
      platform: item.platform,
      account: item.account,
      title: item.title,
      description: item.description,
      tags: item.tags,
      ...(item.coverTitleOverride !== undefined
        ? { coverTitleOverride: item.coverTitleOverride }
        : {}),
      ...(item.coverTemplateId !== undefined
        ? { coverTemplateId: item.coverTemplateId }
        : {}),
      ...(item.appliedCoverGeneration
        ? {
            appliedCoverGeneration: {
              assetId: item.appliedCoverGeneration.assetId,
              templateId: item.appliedCoverGeneration.templateId,
              title: item.appliedCoverGeneration.title,
            },
          }
        : {}),
      ...(item.scheduledAt ? { scheduledAt: item.scheduledAt } : {}),
    };
  });
}

/** `<input type="datetime-local">` value (local wall clock) → ISO instant, or null. */
export function isoFromLocalDateTimeInput(value: string): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

/** ISO instant → `<input type="datetime-local">` value in the viewer's zone. */
export function localDateTimeInputFromIso(value: string | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

// 服务端要求至少提前 2 分钟，并以服务端时钟校验；客户端多留 1 分钟余量，避免本机
// 时钟偏慢或提交途中耗时导致刚好卡在边界被服务端 422 拒绝。
const PUBLISH_SCHEDULE_MIN_LEAD_MS = 3 * 60 * 1000;
const PUBLISH_SCHEDULE_MAX_LEAD_MS = 30 * 24 * 60 * 60 * 1000;

export function validatePublishSchedule(
  iso: string | null,
  now: Date = new Date(),
): string | null {
  if (iso === null) return null;
  const at = new Date(iso).getTime();
  if (Number.isNaN(at)) return "请填写有效的定时时间。";
  if (at < now.getTime() + PUBLISH_SCHEDULE_MIN_LEAD_MS)
    return "定时发布至少需要提前 3 分钟。";
  if (at > now.getTime() + PUBLISH_SCHEDULE_MAX_LEAD_MS)
    return "定时发布最多只能提前 30 天。";
  return null;
}

function newPublishDraft(
  asset: StudioAsset | undefined,
  review: boolean,
): StudioPublishDraft {
  return {
    id: `publish-${asset?.id ?? "unsaved"}`,
    assetId: asset?.id ?? "",
    coverId: asset?.id,
    platform: "抖音",
    account: review ? "张工说乡墅" : "",
    title: asset?.name ?? "",
    description: review
      ? "主体之外，门窗、水电、防水和庭院，也要提前规划。"
      : "",
    tags: review ? ["农村自建房", "建房预算"] : [],
  };
}

export function PublishPage() {
  const {
    data,
    navigate,
    notify,
    patchState,
    review,
    state,
    user,
    updateData,
  } = useStudio();
  const notifyRef = useRef(notify);
  notifyRef.current = notify;
  // 模板图来自接口；生成候选只驻留本页，确认后才转存并应用。
  const [coverSource, setCoverSource] = useState<"frames" | "templates">(
    "frames",
  );
  const [coverStyles, setCoverStyles] = useState<
    Array<{ id: string; title: string; url: string }>
  >([]);
  const [coverStylesLoading, setCoverStylesLoading] = useState(false);
  const [coverStylesError, setCoverStylesError] = useState("");
  const [generatingCover, setGeneratingCover] = useState(false);
  const [generatedCover, setGeneratedCover] =
    useState<GeneratedCoverPreview | null>(null);
  const completedResultIds = new Set(
    data.tasks
      .filter((task) => taskHasDeliverable(task) && task.resultId)
      .map((task) => task.resultId),
  );
  const [reload, setReload] = useState(0);
  const [loadedDraft, setLoadedDraft] = useState<{
    userId: string;
    reload: number;
    revision: number;
  } | null>(null);
  // 重读失败时保留手写文案，不能用上一次响应解锁本次编辑。
  const currentDraft =
    loadedDraft?.userId === user.id && loadedDraft?.reload === reload
      ? loadedDraft
      : null;
  const cloudRevision = review ? 0 : (currentDraft?.revision ?? null);
  const [cloudError, setCloudError] = useState("");
  const [actionError, setActionError] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [accountReload, setAccountReload] = useState(0);
  // Delivery accounts live on the server (cloud QR logins + imported desktop logins);
  // local WebView2 profiles only back the manual "前往官方发布" fallback on desktop.
  const [accounts, setAccounts] = useState<CloudPublishAccount[]>([]);
  const [localProfiles, setLocalProfiles] = useState<LocalPublishAccount[]>([]);
  const [recordsToken, setRecordsToken] = useState(0);
  const [scheduleMode, setScheduleMode] = useState<"now" | "later">("now");
  const [scheduleInput, setScheduleInput] = useState("");
  const [cloudVideos, setCloudVideos] = useState<{
    requested: string[];
    available: string[];
  }>({ requested: [], available: [] });
  const operation = useRef(0);
  const mutationPending = useRef(false);
  const coverOperation = useRef(0);
  const coverOwnsMutation = useRef(false);
  const coverUploadAbort = useRef<AbortController | null>(null);
  const coverInput = useRef<HTMLInputElement>(null);
  const coverContextKey = JSON.stringify([
    user.id,
    user.role,
    review,
    state.selectedAssetId,
    reload,
  ]);
  const coverContextRef = useRef<string | null>(coverContextKey);
  // 渲染时立即隔离旧请求，不能等到 effect 才发现已切换用户或成片。
  coverContextRef.current = coverContextKey;
  useEffect(() => {
    coverContextRef.current = coverContextKey;
    setGeneratedCover(null);
    setGeneratingCover(false);
    setCoverStylesLoading(false);
    setCoverStylesError("");
    if (coverOwnsMutation.current) {
      coverOwnsMutation.current = false;
      mutationPending.current = false;
      setActionBusy(false);
    }
    return () => {
      coverOperation.current += 1;
      coverContextRef.current = null;
      coverUploadAbort.current?.abort();
      coverUploadAbort.current = null;
    };
  }, [coverContextKey]);
  useEffect(() => {
    const current = ++operation.current;
    if (review) return;
    setLoadedDraft(null);
    setCloudError("");
    setCloudVideos({ requested: [], available: [] });
    void (async () => {
      try {
        const record = await getStudioDraft("publishing");
        const drafts = parsePublishDrafts(record.payload.drafts);
        const ids = [
          ...new Set(
            drafts.flatMap((draft) => [
              draft.assetId,
              ...(draft.coverId ? [draft.coverId] : []),
            ]),
          ),
        ];
        const materials = ids.length
          ? await resolveMaterials(
              ids.map((id) => (id.startsWith("asset:") ? id : `asset:${id}`)),
            )
          : { items: [] };
        if (operation.current !== current) return;
        const previewResults = await Promise.allSettled(
          materials.items.map(async (item) => {
            const asset = studioAssetFromMaterial(item);
            if (!item.asset_id || !item.allowed_actions.includes("preview"))
              return asset;
            return {
              ...asset,
              url: (await getAssetDownloadUrl(item.asset_id)).url,
            };
          }),
        );
        if (operation.current !== current) return;
        const assets = previewResults.map((result, index) =>
          result.status === "fulfilled"
            ? result.value
            : studioAssetFromMaterial(materials.items[index]),
        );
        if (previewResults.some((result) => result.status === "rejected"))
          setActionError(
            "部分草稿素材预览暂时不可用，可重新加载；草稿内容已保留。",
          );
        setCloudVideos({
          requested: drafts.map((draft) => draft.assetId),
          available: materials.items
            .filter(
              (item) =>
                item.media_type === "video" &&
                item.status === "ready" &&
                item.allowed_actions.includes("download"),
            )
            .map((item) => item.asset_id ?? item.id),
        });
        updateData((previous) => ({
          ...previous,
          assets: [
            ...previous.assets.filter(
              (asset) => !assets.some((next) => next.id === asset.id),
            ),
            ...assets,
          ],
        }));
        patchState({ publishDrafts: drafts });
        setLoadedDraft({ userId: user.id, reload, revision: record.revision });
      } catch (cause) {
        if (operation.current !== current) return;
        if (apiErrorCode(cause) === "STUDIO_DRAFT_NOT_FOUND") {
          patchState({ publishDrafts: [] });
          setLoadedDraft({ userId: user.id, reload, revision: 0 });
        } else
          setCloudError(
            cause instanceof Error
              ? cause.message
              : "读取发布草稿失败，请重试。",
          );
      }
    })();
    return () => {
      operation.current += 1;
    };
  }, [review, user.id, reload, patchState, updateData]);
  useEffect(
    () =>
      onPublishAccountsChanged(() => setAccountReload((value) => value + 1)),
    [],
  );
  useEffect(() => {
    void reload;
    void accountReload;
    let active = true;
    setAccounts([]);
    setLocalProfiles([]);
    if (review) return;
    void listCloudPublishAccounts()
      .then((value) => {
        if (active) setAccounts(value);
      })
      .catch((cause) => {
        if (active)
          setActionError(
            cause instanceof Error ? cause.message : "读取发布账号失败",
          );
      });
    if (canUseLocalPublishAccounts())
      void listLocalPublishAccounts(user.id)
        .then((value) => {
          if (active) setLocalProfiles(value);
        })
        .catch(() => {
          // Manual fallback only; the server-side list is the delivery source.
        });
    return () => {
      active = false;
    };
  }, [user.id, review, reload, accountReload]);
  // 工作台可能还保留着上个用户的草稿，当前用户读取成功后才能显示。
  const publishDrafts =
    cloudRevision === null ? undefined : state.publishDrafts;
  const selectedAsset = data.assets.find(
    (asset) =>
      asset.id === state.selectedAssetId &&
      asset.kind === "video" &&
      (cloudVideos.requested.includes(asset.id)
        ? cloudVideos.available.includes(asset.id)
        : completedResultIds.size === 0 || completedResultIds.has(asset.id)),
  );
  const coverCandidates = [
    ...(selectedAsset ? [selectedAsset] : []),
    ...data.assets.filter(
      (asset) =>
        asset.id !== selectedAsset?.id &&
        asset.kind === "image" &&
        (asset.id === formCoverId(publishDrafts, state.selectedAssetId) ||
          Boolean(asset.personId) ||
          asset.group.includes("场景") ||
          asset.group === "发布封面"),
    ),
  ];
  const savedDraftForAsset = publishDrafts?.find(
    (draft) => draft.assetId === selectedAsset?.id,
  );
  const visibleDrafts =
    publishDrafts ??
    (review && selectedAsset ? [newPublishDraft(selectedAsset, review)] : []);
  const [form, setForm] = useState<StudioPublishDraft>(
    () => savedDraftForAsset ?? newPublishDraft(selectedAsset, review),
  );
  const [tagInput, setTagInput] = useState("");
  const [tagError, setTagError] = useState("");
  const [publishTab, setPublishTab] =
    useState<(typeof PUBLISH_TABS)[number][0]>("editor");
  const [coverExpanded, setCoverExpanded] = useState(false);
  const [toolsExpanded, setToolsExpanded] = useState(false);
  const [saveNotice, setSaveNotice] = useState(false);
  useEffect(() => {
    void coverContextKey;
    setTagInput("");
    setTagError("");
    setSaveNotice(false);
  }, [coverContextKey]);
  const selectedTemplate = form.coverTemplateId ?? "";
  const coverTitle = form.coverTitleOverride ?? form.title;
  const effectiveCoverTitle = coverTitle.trim();
  const coverTitleError = !effectiveCoverTitle
    ? "请填写封面标题。"
    : effectiveCoverTitle.length > COVER_TITLE_LIMIT
      ? "封面标题不能超过 500 字。"
      : "";
  const coverInputsRef = useRef({
    draftId: form.id,
    title: effectiveCoverTitle,
    templateId: selectedTemplate,
  });
  coverInputsRef.current = {
    draftId: form.id,
    title: effectiveCoverTitle,
    templateId: selectedTemplate,
  };
  const coverPreview =
    generatedCover?.contextKey === coverContextKey &&
    generatedCover.draftId === form.id
      ? generatedCover
      : null;
  const previewStale = Boolean(
    coverPreview &&
      (coverPreview.title !== effectiveCoverTitle ||
        coverPreview.templateId !== selectedTemplate),
  );
  const appliedCoverStale = Boolean(
    form.appliedCoverGeneration &&
      form.coverId === form.appliedCoverGeneration.assetId &&
      (form.appliedCoverGeneration.title !== effectiveCoverTitle ||
        form.appliedCoverGeneration.templateId !== selectedTemplate),
  );
  const coverEditingBlocked =
    review ||
    user.role === "auditor" ||
    !selectedAsset ||
    form.assetId !== selectedAsset.id ||
    cloudRevision === null ||
    actionBusy;
  const draftCount = visibleDrafts.length;
  const kuaishou = form.platform === "快手";
  const isScheduled = !kuaishou && scheduleMode === "later";
  const tagLimit = kuaishou ? KUAISHOU_TAG_LIMIT : 10;
  const platformAccounts = accounts.filter(
    (account) =>
      publishPlatformNames[account.platform] === form.platform &&
      (!kuaishou || account.source === "cloud"),
  );
  const selectedAccount = platformAccounts.find(
    (account) => account.id === form.account,
  );
  const selectedLocalProfile =
    selectedAccount && !kuaishou
      ? localProfiles.find(
          (profile) =>
            profile.platform === selectedAccount.platform &&
            profile.platform_user_id === selectedAccount.platform_user_id,
        )
      : undefined;
  const platformDeliverable = form.platform !== "小红书";
  const publishBlocked =
    selectedAccount?.status !== "connected" ||
    !selectedAsset ||
    !platformDeliverable ||
    review ||
    actionBusy ||
    generatingCover ||
    appliedCoverStale ||
    cloudRevision === null ||
    user.role === "auditor" ||
    (kuaishou && (!form.title.trim() || form.tags.length > tagLimit));
  const selectedCover =
    coverCandidates.find((asset) => asset.id === form.coverId) ??
    coverCandidates[0];

  // 切换或重读草稿后先同步表单。刷新素材、保存后递增版本号都不应再次回填。
  const formSource = JSON.stringify([
    review,
    state.selectedAssetId,
    savedDraftForAsset?.id,
    reload,
  ]);
  const [appliedForm, setAppliedForm] = useState({
    userId: user.id,
    source: "",
  });
  const formReady =
    cloudRevision !== null &&
    (!state.selectedAssetId || Boolean(selectedAsset));
  // 点开素材暂缺的草稿也会切换表单，返回时必须再核对实际成片。
  const formMatchesAsset = form.assetId === (selectedAsset?.id ?? "");
  if (
    appliedForm.userId !== user.id ||
    (formReady && (!formMatchesAsset || appliedForm.source !== formSource))
  ) {
    setAppliedForm({ userId: user.id, source: formReady ? formSource : "" });
    const next = formReady
      ? (savedDraftForAsset ?? newPublishDraft(selectedAsset, review))
      : newPublishDraft(undefined, review);
    const scheduledAt = next.platform === "快手" ? undefined : next.scheduledAt;
    setForm(next);
    setScheduleMode(scheduledAt ? "later" : "now");
    setScheduleInput(localDateTimeInputFromIso(scheduledAt));
  }

  const updateForm = (patch: Partial<StudioPublishDraft>) => {
    setSaveNotice(false);
    setForm((current) => ({ ...current, ...patch }));
  };

  const normalizedTag = tagInput
    .trim()
    .replace(/^[#＃]+/u, "")
    .trim();
  const editorDisabled = actionBusy || !formReady;
  const tagInputDisabled = editorDisabled || form.tags.length >= tagLimit;
  const coverPoster =
    selectedCover?.kind === "image" ? selectedCover.url : selectedCover?.poster;
  const copyContextKey = JSON.stringify([
    coverContextKey,
    form.id,
    form.platform,
  ]);
  const scheduledIso = isScheduled
    ? isoFromLocalDateTimeInput(scheduleInput)
    : null;
  const publishReady =
    !publishBlocked &&
    (!isScheduled ||
      Boolean(scheduledIso && !validatePublishSchedule(scheduledIso)));

  function addTag() {
    if (tagInputDisabled || !normalizedTag) return;
    if (Array.from(normalizedTag).length > 40) {
      setTagError("单个话题标签最多 40 个字。");
      return;
    }
    if (form.tags.includes(normalizedTag)) {
      setTagError("这个话题标签已添加。");
      return;
    }
    updateForm({ tags: [...form.tags, normalizedTag] });
    setTagInput("");
    setTagError("");
  }

  const savePublishDraft = async () => {
    if (
      !selectedAsset ||
      mutationPending.current ||
      cloudRevision === null ||
      user.role === "auditor"
    )
      return;
    const scheduledAt = isScheduled
      ? (isoFromLocalDateTimeInput(scheduleInput) ?? undefined)
      : undefined;
    const savedDraft = {
      ...form,
      scheduledAt,
      id: savedDraftForAsset?.id ?? `publish-${selectedAsset.id}`,
      assetId: selectedAsset.id,
      coverId: selectedCover?.id,
    };
    const currentDrafts = publishDrafts ?? [];
    const drafts = savedDraftForAsset
      ? currentDrafts.map((draft) =>
          draft.id === savedDraftForAsset.id ? savedDraft : draft,
        )
      : [...currentDrafts, savedDraft];
    if (drafts.length > 50) {
      setActionError("最多保存 50 条发布草稿，请先移除旧草稿。");
      return;
    }
    mutationPending.current = true;
    setActionBusy(true);
    setActionError("");
    const current = operation.current;
    try {
      if (!review) {
        const record = await saveStudioDraft(
          "publishing",
          { drafts },
          false,
          cloudRevision,
        );
        if (current !== operation.current) return;
        setLoadedDraft({ userId: user.id, reload, revision: record.revision });
      }
      patchState({ publishDrafts: drafts });
      setForm(savedDraft);
      setSaveNotice(true);
    } catch (cause) {
      if (current === operation.current)
        setActionError(
          cause instanceof Error ? cause.message : "保存草稿失败，请重试。",
        );
    } finally {
      mutationPending.current = false;
      if (current === operation.current) setActionBusy(false);
    }
  };

  async function submitPublish() {
    if (
      publishBlocked ||
      !selectedAsset ||
      !selectedAccount ||
      mutationPending.current
    )
      return;
    const scheduledAt = isScheduled
      ? isoFromLocalDateTimeInput(scheduleInput)
      : null;
    if (isScheduled && scheduledAt === null) {
      setActionError("请填写定时发布时间。");
      return;
    }
    const scheduleError = validatePublishSchedule(scheduledAt);
    if (scheduleError) {
      setActionError(scheduleError);
      return;
    }
    const title = form.title.trim();
    if (
      kuaishou &&
      !window.confirm(
        `确认立即将成片「${selectedAsset.name}」发布到快手账号「${selectedAccount.username}」（${selectedAccount.platform_user_id}）？\n发布标题：${title}`,
      )
    )
      return;
    await perform(async () => {
      try {
        const record = await createPublishRecord({
          account_id: selectedAccount.id,
          video_material_id:
            selectedAsset.materialId ??
            `asset:${selectedAsset.assetId ?? selectedAsset.id}`,
          cover_material_id:
            selectedCover && selectedCover.kind === "image"
              ? (selectedCover.materialId ??
                `asset:${selectedCover.assetId ?? selectedCover.id}`)
              : null,
          title,
          description: form.description.trim(),
          tags: form.tags,
          scheduled_at: scheduledAt,
          ...(kuaishou ? { options: {}, publish_confirmed: true } : {}),
        });
        setRecordsToken((value) => value + 1);
        if (kuaishou && record.status === "submission_unknown") {
          setActionError(KUAISHOU_VERIFICATION_MESSAGE);
          return;
        }
        const platformName = publishPlatformNames[record.platform];
        notifyRef.current(
          record.scheduled_at
            ? `已加入定时发布队列 · ${platformName}`
            : `已提交发布 · ${platformName}`,
        );
      } catch (cause) {
        if (!kuaishou || apiErrorCode(cause) !== "PUBLISH_SUBMISSION_UNKNOWN")
          throw cause;
        setRecordsToken((value) => value + 1);
        setActionError(KUAISHOU_VERIFICATION_MESSAGE);
      }
    });
  }

  async function generateCover() {
    if (
      coverEditingBlocked ||
      mutationPending.current ||
      coverTitleError ||
      !selectedTemplate ||
      !selectedAsset
    )
      return;
    const current = ++coverOperation.current;
    const contextKey = coverContextKey;
    const snapshot = {
      contextKey,
      draftId: form.id,
      videoName: selectedAsset.name,
      templateId: selectedTemplate,
      templateTitle:
        coverStyles.find((style) => style.id === selectedTemplate)?.title ??
        selectedTemplate,
      title: effectiveCoverTitle,
    };
    const isCurrent = () =>
      coverOperation.current === current &&
      coverContextRef.current === contextKey;
    mutationPending.current = true;
    coverOwnsMutation.current = true;
    setGeneratingCover(true);
    setActionError("");
    try {
      const generated = await generateCoverFromTemplate({
        canvasPreset: "9:16",
        content: snapshot.title,
        template: snapshot.templateId,
      });
      if (!isCurrent()) return;
      if (!generated.imageBase64)
        throw new Error("未收到封面图片，请重新生成。");
      setGeneratedCover({ ...snapshot, imageBase64: generated.imageBase64 });
    } catch (cause) {
      if (isCurrent())
        setActionError(
          cause instanceof Error ? cause.message : "生成封面失败，请稍后重试。",
        );
    } finally {
      if (isCurrent()) {
        mutationPending.current = false;
        coverOwnsMutation.current = false;
        setGeneratingCover(false);
      }
    }
  }

  async function applyGeneratedCover() {
    if (!coverPreview || previewStale || coverEditingBlocked) return;
    try {
      const bytes = Uint8Array.from(atob(coverPreview.imageBase64), (char) =>
        char.charCodeAt(0),
      );
      await uploadCover(
        new File([bytes], `封面-${Date.now()}.jpg`, { type: "image/jpeg" }),
        coverPreview,
      );
    } catch {
      setActionError("封面图片读取失败，请重新生成。");
    }
  }

  async function uploadCover(file: File, generated?: GeneratedCoverPreview) {
    if (coverEditingBlocked || mutationPending.current) return;
    if (!file.type.startsWith("image/") || file.size > 20 * 1024 * 1024) {
      setActionError("封面请选择 20 MB 以内的图片。");
      return;
    }
    const current = ++coverOperation.current;
    const contextKey = coverContextKey;
    const isCurrent = () =>
      coverOperation.current === current &&
      coverContextRef.current === contextKey;
    const matchesGeneratedInputs = () =>
      !generated ||
      (generated.contextKey === contextKey &&
        generated.draftId === coverInputsRef.current.draftId &&
        generated.title === coverInputsRef.current.title &&
        generated.templateId === coverInputsRef.current.templateId);
    if (!matchesGeneratedInputs()) return;
    const controller = new AbortController();
    coverUploadAbort.current = controller;
    mutationPending.current = true;
    coverOwnsMutation.current = true;
    setActionBusy(true);
    setActionError("");
    try {
      const intent = await createMaterialUploadIntent(file, {
        title: file.name,
        group: "发布封面",
      });
      if (!isCurrent()) return;
      const asset = studioAssetFromMaterial(
        await putMaterial(intent, file, () => {}, controller.signal),
      );
      if (!isCurrent()) return;
      asset.url = (await getAssetDownloadUrl(asset.assetId ?? asset.id)).url;
      if (!isCurrent() || !matchesGeneratedInputs()) return;
      if (!asset.url) throw new Error("读取封面预览失败，请重试。");
      updateData((previous) => ({
        ...previous,
        assets: [
          ...previous.assets.filter((item) => item.id !== asset.id),
          asset,
        ],
      }));
      updateForm({
        coverId: asset.id,
        appliedCoverGeneration: generated
          ? {
              assetId: asset.id,
              templateId: generated.templateId,
              title: generated.title,
            }
          : undefined,
      });
      if (generated)
        setGeneratedCover((preview) =>
          preview === generated
            ? { ...preview, appliedAssetId: asset.id }
            : preview,
        );
      notifyRef.current("封面已应用，可继续发布。");
    } catch (cause) {
      if (isCurrent())
        setActionError(cause instanceof Error ? cause.message : "上传封面失败");
    } finally {
      if (isCurrent()) {
        mutationPending.current = false;
        coverOwnsMutation.current = false;
        coverUploadAbort.current = null;
        setActionBusy(false);
      }
    }
  }
  async function perform(action: () => Promise<void>) {
    if (mutationPending.current) return;
    mutationPending.current = true;
    setActionBusy(true);
    setActionError("");
    try {
      await action();
    } catch (cause) {
      setActionError(
        cause instanceof Error ? cause.message : "操作失败，请重试。",
      );
    } finally {
      mutationPending.current = false;
      setActionBusy(false);
    }
  }

  const downloadSelectedVideo = () =>
    selectedAsset &&
    perform(() =>
      downloadMaterialAsset(
        selectedAsset.materialId ?? selectedAsset.assetId ?? selectedAsset.id,
        `${form.title || "发布视频"}.mp4`,
      ),
    );
  const copyPublishText = () =>
    perform(() =>
      navigator.clipboard.writeText(
        [
          form.title,
          form.description,
          form.tags.map((tag) => `#${tag}`).join(" "),
        ]
          .filter(Boolean)
          .join("\n"),
      ),
    );

  async function removeCurrentDraft() {
    if (
      !savedDraftForAsset ||
      cloudRevision === null ||
      !window.confirm("移除当前发布草稿？视频与封面素材会保留。")
    )
      return;
    const current = operation.current;
    const drafts = (publishDrafts ?? []).filter(
      (draft) => draft.id !== savedDraftForAsset.id,
    );
    await perform(async () => {
      if (!review) {
        const record = await saveStudioDraft(
          "publishing",
          { drafts },
          false,
          cloudRevision,
        );
        if (current !== operation.current) return;
        setLoadedDraft({ userId: user.id, reload, revision: record.revision });
      }
      patchState({ publishDrafts: drafts });
      setForm(newPublishDraft(selectedAsset, review));
      setSaveNotice(false);
    });
  }

  return (
    <section className="content-page content-publish">
      <header className="content-title">
        <h1>发布管理</h1>
      </header>
      <nav aria-label="发布管理视图" className="content-publish-navigation">
        {PUBLISH_TABS.map(([tab, label]) => (
          <Button
            aria-current={publishTab === tab ? "page" : undefined}
            key={tab}
            onClick={() => setPublishTab(tab)}
            variant="quiet"
          >
            {label}
          </Button>
        ))}
        <Button
          aria-expanded={publishTab === "editor" && toolsExpanded}
          aria-controls="publish-tools"
          className="content-publish-tool-toggle"
          onClick={() => {
            setPublishTab("editor");
            setToolsExpanded(publishTab !== "editor" || !toolsExpanded);
          }}
          variant="quiet"
        >
          发布工具
        </Button>
      </nav>
      <section hidden={publishTab !== "drafts"} aria-label="发布草稿">
        <Panel className="content-publish-drafts">
          <div className="content-publish-draft-tabs">
            <strong>
              发布草稿 <b>{draftCount}</b>
            </strong>
            <span>草稿保存在云端，可反复编辑</span>
          </div>
          {visibleDrafts.length ? (
            visibleDrafts.map((draft) => {
              const draftAsset = data.assets.find(
                (asset) => asset.id === draft.assetId,
              );
              const isReviewSample = !publishDrafts;
              return (
                <button
                  className="content-publish-draft-card"
                  key={draft.id}
                  disabled={actionBusy || cloudRevision === null}
                  onClick={() => {
                    setForm(draft);
                    setSaveNotice(false);
                    setScheduleMode(
                      draft.scheduledAt && draft.platform !== "快手"
                        ? "later"
                        : "now",
                    );
                    setScheduleInput(
                      localDateTimeInputFromIso(draft.scheduledAt),
                    );
                    setPublishTab("editor");
                    patchState({ selectedAssetId: draft.assetId });
                  }}
                  type="button"
                >
                  {draftAsset ? (
                    <Media
                      asset={draftAsset}
                      alt={`${draft.title} 草稿封面`}
                      presentation="video"
                    />
                  ) : (
                    <div className="content-publish-draft-card-empty">
                      <Icon name="video" />
                    </div>
                  )}
                  <span>
                    <strong>{draft.title || "未命名发布草稿"}</strong>
                    <small>来源：任务中心</small>
                    <i>已保存 · 待发布</i>
                    <small>{isReviewSample ? "审核示例" : "云端草稿"}</small>
                  </span>
                </button>
              );
            })
          ) : (
            <Empty
              title="暂无发布草稿"
              description={
                selectedAsset
                  ? "填写右侧信息后保存到云端。"
                  : "从任务中心选择一条已完成的视频后创建草稿。"
              }
            />
          )}
          <div className="content-publish-draft-actions">
            <Button
              disabled={
                !savedDraftForAsset ||
                cloudRevision === null ||
                actionBusy ||
                generatingCover ||
                user.role === "auditor"
              }
              onClick={() => void removeCurrentDraft()}
            >
              移除当前草稿
            </Button>
          </div>
        </Panel>
        {actionError && publishTab === "drafts" && (
          <p role="alert">{actionError}</p>
        )}
      </section>
      <section hidden={publishTab !== "records"} aria-label="历史发布记录">
        <Panel className="content-publish-history">
          <h2>发布记录</h2>
          {review ? (
            <Empty title="暂无发布记录" />
          ) : (
            <PublishRecordsPanel
              refreshToken={recordsToken}
              disabled={actionBusy || user.role === "auditor"}
            />
          )}
        </Panel>
      </section>
      <section hidden={publishTab !== "editor"} aria-label="编辑发布">
        <div hidden={!toolsExpanded} id="publish-tools">
          <section
            aria-labelledby="kuaishou-manual-publish-title"
            className="studio-panel content-publish-manual"
          >
            <div>
              <h2 id="kuaishou-manual-publish-title">快手手动发布</h2>
              <p>
                下载所选成片、复制发布草稿的文案，再到快手创作者中心登录、手动上传并确认发布，结果以快手官方页面为准。
              </p>
              <span>
                {selectedAsset
                  ? `已选择：${selectedAsset.name}`
                  : "尚未选择成片"}
              </span>
            </div>
            <div className="content-publish-manual-actions">
              <Button onClick={() => navigate("tasks")}>
                {selectedAsset ? "更换发布成片" : "选择发布成片"}
              </Button>
              <Button
                disabled={!selectedAsset || review || actionBusy}
                onClick={() => void downloadSelectedVideo()}
              >
                下载所选成片
              </Button>
              <Button
                disabled={!form.title.trim() || review || actionBusy}
                onClick={() => void copyPublishText()}
              >
                复制快手发布文案
              </Button>
              <a
                className="studio-button studio-button--primary"
                href="https://cp.kuaishou.com/article/publish/video"
                rel="noopener noreferrer"
                target="_blank"
                onClick={(event) => {
                  if (!isTauri()) return;
                  event.preventDefault();
                  setActionError("");
                  void invoke<void>("open_kuaishou_creator").catch((cause) => {
                    setActionError(
                      cause instanceof Error
                        ? cause.message
                        : typeof cause === "string"
                          ? cause
                          : "无法打开快手创作者中心，请重试。",
                    );
                  });
                }}
              >
                前往快手手动发布
              </a>
            </div>
          </section>
          <div className="content-publish-tools">
            <Button
              disabled={!selectedAsset || review || actionBusy}
              onClick={() => void downloadSelectedVideo()}
            >
              下载视频
            </Button>
            <Button
              disabled={selectedCover?.kind !== "image" || review || actionBusy}
              onClick={() =>
                selectedCover &&
                void perform(() =>
                  downloadMaterialAsset(
                    selectedCover.materialId ??
                      selectedCover.assetId ??
                      selectedCover.id,
                    selectedCover.name,
                  ),
                )
              }
            >
              下载封面
            </Button>
            <Button
              disabled={!form.title.trim() || review || actionBusy}
              onClick={() => void copyPublishText()}
            >
              复制发布文案
            </Button>
            {!kuaishou && canUseLocalPublishAccounts() && (
              <Button
                disabled={
                  !selectedLocalProfile ||
                  !selectedAsset ||
                  review ||
                  actionBusy ||
                  user.role === "auditor"
                }
                variant="outline"
                onClick={() =>
                  selectedLocalProfile &&
                  void perform(() =>
                    openLocalPublishAccount(user.id, selectedLocalProfile.id),
                  )
                }
              >
                前往官方发布
              </Button>
            )}
            {!review && (
              <Button
                disabled={actionBusy}
                onClick={() => setReload((value) => value + 1)}
              >
                重新加载云端草稿与本机账号
              </Button>
            )}
          </div>
        </div>
        <div className="content-publish-layout">
          <Panel className="content-publish-editor">
            <header className="content-publish-editor-heading">
              <h2>发布内容</h2>
            </header>
            <div className="content-publish-source">
              {selectedAsset?.poster ? (
                <img alt="" src={selectedAsset.poster} />
              ) : (
                <Icon name="video" />
              )}
              <div>
                <strong>{selectedAsset?.name ?? "暂无可发布成片"}</strong>
                {selectedAsset && <small>来自任务中心</small>}
              </div>
              <Button onClick={() => navigate("tasks")} variant="quiet">
                {selectedAsset ? "更换成片" : "选择成片"}
              </Button>
            </div>
            <div className="content-publish-fields">
              <PublishCopyField
                aiDisabled={!selectedAsset || user.role === "auditor"}
                disabled={editorDisabled}
                draft={form}
                field="title"
                key={`${copyContextKey}-title`}
                onChange={(title) => updateForm({ title })}
                required={kuaishou}
                review={review}
              />
              {kuaishou && !form.title.trim() && (
                <Hint>请填写快手发布标题。</Hint>
              )}
              <PublishCopyField
                aiDisabled={!selectedAsset || user.role === "auditor"}
                disabled={editorDisabled}
                draft={form}
                field="description"
                key={`${copyContextKey}-description`}
                onChange={(description) => updateForm({ description })}
                review={review}
              />
              <div className="studio-field content-publish-topic">
                <label htmlFor="publish-topic">话题标签</label>
                <div className="content-publish-tags">
                  {form.tags.map((tag) => (
                    <Button
                      key={tag}
                      disabled={editorDisabled}
                      aria-label={`移除标签 ${tag}`}
                      onClick={() => {
                        updateForm({
                          tags: form.tags.filter((value) => value !== tag),
                        });
                        setTagError("");
                      }}
                    >
                      # {tag} ×
                    </Button>
                  ))}
                  <div className="content-publish-tag-entry">
                    <input
                      aria-label="添加标签"
                      id="publish-topic"
                      disabled={tagInputDisabled}
                      onChange={(event) => {
                        setTagInput(event.target.value);
                        setTagError("");
                      }}
                      onKeyDown={(event) => {
                        if (
                          event.key !== "Enter" ||
                          event.nativeEvent.isComposing
                        )
                          return;
                        event.preventDefault();
                        addTag();
                      }}
                      placeholder="输入话题标签"
                      value={tagInput}
                    />
                    <Button
                      disabled={tagInputDisabled || !normalizedTag}
                      onClick={addTag}
                      aria-label="添加话题标签"
                    >
                      <Icon name="plus" size={14} /> 添加
                    </Button>
                  </div>
                </div>
                {tagError && <p role="alert">{tagError}</p>}
                {form.tags.length >= tagLimit && (
                  <small>
                    当前平台最多支持 {tagLimit} 个话题标签。
                    {form.tags.length > tagLimit && "请先移除多余标签。"}
                  </small>
                )}
              </div>
              <section className="content-publish-cover">
                <div className="content-publish-cover-row">
                  <h3>视频封面</h3>
                  {coverPoster && <img alt="当前发布封面" src={coverPoster} />}
                  <Button
                    aria-controls="publish-cover-options"
                    aria-expanded={coverExpanded}
                    onClick={() => setCoverExpanded((open) => !open)}
                    variant="quiet"
                  >
                    {coverExpanded ? "收起封面设置" : "更换封面"}
                  </Button>
                </div>
                {appliedCoverStale ? (
                  <p role="alert">
                    当前封面的标题或模板已变化，请重新生成并使用封面，或选择成片预览图、上传图片后再发布。
                  </p>
                ) : null}
                <div hidden={!coverExpanded} id="publish-cover-options">
                  <div
                    aria-label="封面来源"
                    className="content-cover-source"
                    role="tablist"
                  >
                    <button
                      aria-selected={coverSource === "frames"}
                      role="tab"
                      type="button"
                      onClick={() => setCoverSource("frames")}
                    >
                      成片帧
                    </button>
                    <button
                      aria-selected={coverSource === "templates"}
                      role="tab"
                      type="button"
                      onClick={() => {
                        setCoverSource("templates");
                        if (coverStyles.length === 0 && !coverStylesLoading) {
                          const contextKey = coverContextKey;
                          setCoverStylesLoading(true);
                          setCoverStylesError("");
                          void fetchCoverStyles()
                            .then((items) => {
                              if (coverContextRef.current !== contextKey)
                                return;
                              setCoverStyles(items);
                              if (items.length === 0)
                                setCoverStylesError("暂无可用模板。");
                            })
                            .catch((cause: unknown) => {
                              if (coverContextRef.current !== contextKey)
                                return;
                              setCoverStylesError(
                                cause instanceof Error
                                  ? cause.message
                                  : "读取封面模板失败",
                              );
                            })
                            .finally(() => {
                              if (coverContextRef.current === contextKey)
                                setCoverStylesLoading(false);
                            });
                        }
                      }}
                    >
                      模板封面
                    </button>
                  </div>
                  {coverSource === "templates" ? (
                    <div className="content-cover-templates">
                      {coverStylesLoading ? (
                        <p className="admin-hint">正在读取模板…</p>
                      ) : null}
                      {coverStylesError ? (
                        <p className="admin-hint">{coverStylesError}</p>
                      ) : null}
                      <div className="content-cover-options">
                        {coverStyles.map((style) => (
                          <button
                            aria-label={`选择模板 ${style.title}`}
                            className={
                              selectedTemplate === style.id ? "is-selected" : ""
                            }
                            key={style.id}
                            disabled={coverEditingBlocked}
                            onClick={() =>
                              updateForm({ coverTemplateId: style.id })
                            }
                            type="button"
                          >
                            <img
                              alt={style.title}
                              loading="lazy"
                              src={style.url}
                            />
                            <small>{style.title}</small>
                          </button>
                        ))}
                      </div>
                      <div className="content-cover-generate">
                        <Field label="封面标题">
                          <textarea
                            aria-label="封面标题"
                            disabled={coverEditingBlocked}
                            onChange={(event) =>
                              updateForm({
                                coverTitleOverride: event.target.value,
                              })
                            }
                            rows={2}
                            value={coverTitle}
                          />
                        </Field>
                        <Button
                          disabled={
                            coverEditingBlocked ||
                            form.coverTitleOverride === undefined
                          }
                          onClick={() =>
                            updateForm({ coverTitleOverride: undefined })
                          }
                        >
                          使用发布标题
                        </Button>
                        <Hint>
                          {form.coverTitleOverride === undefined
                            ? "跟随发布标题；可单独修改封面标题。"
                            : "封面标题独立保存，不修改发布标题。"}
                        </Hint>
                        {coverTitleError ? (
                          <p className="admin-hint">{coverTitleError}</p>
                        ) : null}
                        <Button
                          disabled={
                            coverEditingBlocked ||
                            generatingCover ||
                            !selectedTemplate ||
                            Boolean(coverTitleError)
                          }
                          variant="primary"
                          onClick={() => void generateCover()}
                        >
                          {generatingCover ? "生成中…约需 1 分钟" : "生成封面"}
                        </Button>
                        {generatingCover ? (
                          <Hint>正在生成封面，完成后确认使用。</Hint>
                        ) : null}
                        {coverPreview && !generatingCover ? (
                          <div>
                            <img
                              alt="生成的封面预览"
                              className="content-cover-generated"
                              src={`data:image/jpeg;base64,${coverPreview.imageBase64}`}
                            />
                            <p>封面标题：{coverPreview.title}</p>
                            <p>模板：{coverPreview.templateTitle}</p>
                            <p>对应成片：{coverPreview.videoName}</p>
                            {previewStale ? (
                              <p role="status">
                                封面标题或模板已变化，请重新生成。
                              </p>
                            ) : null}
                            <Button
                              disabled={
                                coverEditingBlocked ||
                                previewStale ||
                                coverPreview.appliedAssetId ===
                                  selectedCover?.id
                              }
                              variant="primary"
                              onClick={() => void applyGeneratedCover()}
                            >
                              {coverPreview.appliedAssetId === selectedCover?.id
                                ? "已使用此封面"
                                : "使用此封面"}
                            </Button>
                          </div>
                        ) : null}
                      </div>
                    </div>
                  ) : null}
                  {coverCandidates.length ? (
                    <div className="content-cover-options">
                      {coverCandidates.map((asset, index) => (
                        <button
                          disabled={
                            actionBusy ||
                            generatingCover ||
                            cloudRevision === null
                          }
                          aria-label={`选择封面 ${asset.name}`}
                          className={
                            selectedCover?.id === asset.id ? "is-selected" : ""
                          }
                          key={asset.id}
                          onClick={() => updateForm({ coverId: asset.id })}
                          type="button"
                        >
                          <Media
                            asset={asset}
                            alt={`封面 ${index + 1}`}
                            presentation="video"
                          />
                        </button>
                      ))}
                    </div>
                  ) : (
                    <div className="content-cover-empty">
                      <Icon name="image" />
                      <span>暂无可选封面</span>
                    </div>
                  )}
                  <input
                    hidden
                    ref={coverInput}
                    type="file"
                    accept="image/*"
                    aria-label="上传发布封面"
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      event.target.value = "";
                      if (file) void uploadCover(file);
                    }}
                  />
                  <Button
                    disabled={coverEditingBlocked || generatingCover}
                    variant="outline"
                    onClick={() => coverInput.current?.click()}
                  >
                    上传自定义封面
                  </Button>
                </div>
              </section>
            </div>
            <section className="content-publish-group">
              <h3>发布账号</h3>
              <div className="content-publish-fields">
                <Field label="发布平台">
                  <div className="content-platform-options">
                    {PUBLISH_PLATFORM_LABELS.map((platform) => (
                      <Button
                        disabled={actionBusy || cloudRevision === null}
                        aria-label={platform}
                        aria-pressed={form.platform === platform}
                        key={platform}
                        onClick={() => {
                          // 小红书协议发布器尚未开发（自动发布暂缓）：选择时只提示进度，
                          // 不切换平台，避免用户停留在无法提交发布的状态。
                          if (platform === "小红书") {
                            notifyRef.current(
                              "小红书自动发布正在开发中，敬请期待。",
                            );
                            return;
                          }
                          if (platform === "快手") {
                            setScheduleMode("now");
                            setScheduleInput("");
                          }
                          updateForm({ platform, account: "" });
                        }}
                        variant={
                          form.platform === platform ? "primary" : "outline"
                        }
                      >
                        <PlatformLogo platform={platform} /> {platform}
                        {form.platform === platform && (
                          <Icon name="check" size={14} />
                        )}
                      </Button>
                    ))}
                  </div>
                </Field>
                <Field label="发布账号">
                  {review ? (
                    <div className="content-publish-account">
                      <Button
                        aria-pressed={form.account === "张工说乡墅"}
                        onClick={() => updateForm({ account: "张工说乡墅" })}
                        variant="outline"
                      >
                        张工说乡墅
                      </Button>
                      <span className="content-publish-account-status">
                        审核示例账号
                      </span>
                    </div>
                  ) : platformAccounts.length ? (
                    <div className="content-publish-account">
                      {/* A select cannot render pictures, so the chosen account's
                      avatar sits beside it to confirm the target at a glance. */}
                      {selectedAccount && (
                        <AccountAvatar account={selectedAccount} size={28} />
                      )}
                      <select
                        disabled={actionBusy || cloudRevision === null}
                        aria-label="选择发布账号"
                        value={selectedAccount?.id ?? ""}
                        onChange={(event) =>
                          updateForm({ account: event.target.value })
                        }
                      >
                        <option value="">请选择发布账号</option>
                        {platformAccounts.map((account) => (
                          <option key={account.id} value={account.id}>
                            {account.username} · {account.platform_user_id}
                            {account.status === "invalid"
                              ? "（登录态失效）"
                              : ""}
                          </option>
                        ))}
                      </select>
                      {selectedAccount?.status === "connected" && (
                        <span className="content-publish-account-status">
                          已授权
                        </span>
                      )}
                    </div>
                  ) : (
                    <div className="content-publish-account-empty">
                      <span>尚未连接该平台账号，请先扫码连接</span>
                      <Button
                        onClick={() => navigate("profile")}
                        variant="quiet"
                      >
                        前往用户档案管理账号
                      </Button>
                    </div>
                  )}
                  {selectedAccount?.status === "invalid" && (
                    <p role="alert">
                      该账号登录态已失效，请在用户档案中重新扫码后再发布。
                    </p>
                  )}
                  {!platformDeliverable && (
                    <p role="status">
                      小红书自动发布正在开发中；现在可保存草稿、复制文案后前往官方页面发布。
                    </p>
                  )}
                </Field>
              </div>
            </section>
            <section className="content-publish-group">
              <h3>发布时间</h3>
              {kuaishou ? (
                <Hint>快手目前仅支持立即发布。</Hint>
              ) : (
                <fieldset
                  aria-label="发布时间"
                  className="content-publish-schedule"
                >
                  <label>
                    <input
                      type="radio"
                      name="publish-schedule"
                      checked={!isScheduled}
                      disabled={editorDisabled}
                      onChange={() => {
                        setScheduleMode("now");
                        setSaveNotice(false);
                      }}
                    />
                    立即发布
                  </label>
                  <label>
                    <input
                      type="radio"
                      name="publish-schedule"
                      checked={isScheduled}
                      disabled={editorDisabled}
                      onChange={() => {
                        setScheduleMode("later");
                        setSaveNotice(false);
                      }}
                    />
                    定时发布
                  </label>
                  {isScheduled && (
                    <input
                      type="datetime-local"
                      aria-label="定时发布时间"
                      disabled={actionBusy || cloudRevision === null}
                      min={localDateTimeInputFromIso(
                        new Date(
                          Date.now() + PUBLISH_SCHEDULE_MIN_LEAD_MS,
                        ).toISOString(),
                      )}
                      value={scheduleInput}
                      onChange={(event) => {
                        setScheduleInput(event.target.value);
                        setSaveNotice(false);
                      }}
                    />
                  )}
                </fieldset>
              )}
            </section>
          </Panel>
          <Panel className="content-publish-preview">
            <header className="content-publish-editor-heading">
              <h2>作品预览</h2>
              <span>
                <PlatformLogo platform={form.platform} /> {form.platform}
              </span>
            </header>
            {selectedAsset ? (
              <Media
                asset={selectedAsset}
                alt={`${selectedAsset.name} 视频预览`}
                aspectRatio="9:16"
              />
            ) : (
              <Empty title="选择成片后可预览" />
            )}
            {selectedAsset && (
              <p
                className="content-publish-readiness"
                data-ready={publishReady}
              >
                <Icon name={publishReady ? "check" : "info"} size={16} />
                {publishReady
                  ? "发布前检查通过"
                  : review
                    ? "审核预览"
                    : "请确认发布账号与设置"}
              </p>
            )}
          </Panel>
        </div>
        <div className="content-publish-messages">
          {saveNotice && (
            <p className="content-publish-save-notice" role="status">
              {review
                ? "已保存审核示例草稿，未同步到云端。"
                : "已保存到云端，可在刷新后继续编辑。"}
            </p>
          )}
          {cloudRevision === null && !cloudError && (
            <p role="status">正在加载云端发布草稿…</p>
          )}
          {cloudError && <p role="alert">{cloudError}</p>}
          {actionError && <p role="alert">{actionError}</p>}
          {cloudError && !review && (
            <Button
              disabled={actionBusy}
              onClick={() => setReload((value) => value + 1)}
            >
              重新加载草稿
            </Button>
          )}
        </div>
        <footer className="content-publish-actions studio-panel">
          <Button
            disabled={
              !selectedAsset ||
              actionBusy ||
              generatingCover ||
              cloudRevision === null ||
              user.role === "auditor"
            }
            onClick={() => void savePublishDraft()}
            variant="outline"
          >
            保存草稿
          </Button>
          <Button
            disabled={publishBlocked}
            variant="primary"
            onClick={() => void submitPublish()}
          >
            {isScheduled ? "定时发布" : "立即发布"}
          </Button>
        </footer>
      </section>
    </section>
  );
}
