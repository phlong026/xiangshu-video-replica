import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  type AccountDiagnosisAvailability,
  type AccountDiagnosisDimension,
  type AccountDiagnosisHistoryItem,
  type AccountDiagnosisResult,
  type AccountDiagnosisV2Evidence,
  type AccountDiagnosisV2Quote,
  type AccountDiagnosisV2Report,
  type AccountDiagnosisV2Task,
  CUSTOMER_SESSION_EXPIRED_EVENT,
  CUSTOMER_SESSION_REPLACED_EVENT,
  CUSTOMER_SESSION_REVOKED_EVENT,
  cancelDiagnosisCreationDraft,
  confirmDiagnosisTopic,
  createAccountDiagnosis,
  createAccountDiagnosisV2Task,
  getAccountDiagnosis,
  getAccountDiagnosisEntryAvailability,
  getAccountDiagnosisV2Evidence,
  getAccountDiagnosisV2EvidencePng,
  getAccountDiagnosisV2Report,
  getAccountDiagnosisV2Task,
  listAccountDiagnoses,
  lookupAccountDiagnosisV2Task,
  prepareDiagnosisCreationDraft,
  SESSION_EXPIRED_EVENT,
} from "../api";
import { CustomerRechargeDialog } from "../customer/CustomerRechargeDialog";
import { useStudio } from "./context";
import { Button } from "./ui";
import "./account-diagnosis.css";

const LEVEL_LABEL: Record<string, string> = {
  high: "高危",
  medium: "中危",
  low: "低危",
};

const RATING_CLASS: Record<string, string> = {
  优质: "is-excellent",
  正常: "is-normal",
  待优化: "is-warning",
  风险: "is-risk",
};

function formatCount(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value >= 100_000_000) return `${(value / 100_000_000).toFixed(1)} 亿`;
  if (value >= 10_000) return `${(value / 10_000).toFixed(1)} 万`;
  return String(value);
}

function normalized(dimension: AccountDiagnosisDimension): number {
  if (dimension.effective_full <= 0) return 0;
  return Math.round((dimension.score / dimension.effective_full) * 1000) / 10;
}

const RADAR_SIZE = 220;
const RADAR_CENTER = RADAR_SIZE / 2;
const RADAR_RADIUS = 86;

function radarPoint(index: number, total: number, ratio: number): string {
  const angle = (Math.PI * 2 * index) / total - Math.PI / 2;
  const r = RADAR_RADIUS * ratio;
  return `${RADAR_CENTER + Math.cos(angle) * r},${RADAR_CENTER + Math.sin(angle) * r}`;
}

/** 六维雷达：确定性 SVG（无图表库依赖），维度顺序与报告一致。 */
function DimensionRadar({
  dimensions,
}: {
  dimensions: AccountDiagnosisDimension[];
}) {
  if (dimensions.length === 0) return null;
  const total = dimensions.length;
  const rings = [0.25, 0.5, 0.75, 1];
  const values = dimensions.map((dimension) =>
    Math.max(0, Math.min(1, normalized(dimension) / 100)),
  );
  const polygon = values
    .map((ratio, index) => radarPoint(index, total, ratio))
    .join(" ");
  return (
    <svg
      className="diag-radar"
      viewBox={`0 0 ${RADAR_SIZE} ${RADAR_SIZE}`}
      role="img"
      aria-label="六维得分雷达图"
    >
      {rings.map((ring) => (
        <polygon
          key={ring}
          className="diag-radar-ring"
          points={dimensions
            .map((_, index) => radarPoint(index, total, ring))
            .join(" ")}
        />
      ))}
      {dimensions.map((dimension, index) => {
        const [x, y] = radarPoint(index, total, 1.18)
          .split(",")
          .map((value) => Number(value));
        return (
          <text
            key={dimension.key}
            className="diag-radar-label"
            x={x}
            y={y}
            textAnchor="middle"
            dominantBaseline="middle"
          >
            {dimension.label.slice(0, 4)}
          </text>
        );
      })}
      <polygon className="diag-radar-value" points={polygon} />
      {values.map((ratio, index) => {
        const [x, y] = radarPoint(index, total, ratio)
          .split(",")
          .map((value) => Number(value));
        return (
          <circle
            key={dimensions[index].key}
            className="diag-radar-dot"
            cx={x}
            cy={y}
            r={3}
          />
        );
      })}
    </svg>
  );
}

/** 历史分数折线：只统计 SUCCEEDED 报告，按时间升序。 */
function ScoreTrend({
  points,
}: {
  points: Array<{ score: number; label: string }>;
}) {
  if (points.length < 2) return null;
  const width = 320;
  const height = 72;
  const padding = 10;
  const scores = points.map((point) => point.score);
  const min = Math.min(...scores, 0);
  const max = Math.max(...scores, 100);
  const step = (width - padding * 2) / (points.length - 1);
  const path = points
    .map((point, index) => {
      const x = padding + index * step;
      const y =
        height -
        padding -
        ((point.score - min) / Math.max(1, max - min)) * (height - padding * 2);
      return `${index === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const [lastX, lastY] = path
    .slice(path.lastIndexOf("L") + 1)
    .split(",")
    .map((value) => Number(value));
  return (
    <svg
      className="diag-trend"
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="历史评分趋势"
    >
      <path className="diag-trend-line" d={path} fill="none" />
      <circle className="diag-trend-dot" cx={lastX} cy={lastY} r={3.5} />
    </svg>
  );
}

function buildReportMarkdown(result: AccountDiagnosisResult): string {
  const doc = result.report;
  if (!doc) return "";
  const lines: string[] = [
    `# 账号诊断：${doc.account.nickname}`,
    "",
    `- 综合评分：${doc.score}（${doc.rating}，${doc.tier_label}量级）`,
    `- 粉丝 ${formatCount(doc.account.followerCount)} · 作品 ${formatCount(doc.account.awemeCount)}`,
    `- 数据口径：${doc.data_level === "L2" ? "播放口径（L2）" : "公开互动口径（L1）"} · 样本 ${doc.sample_size} 条`,
    `- 采集时间：${doc.collectedAt}`,
    "",
    "## 六维评分",
    "",
  ];
  for (const dimension of doc.dimensions) {
    lines.push(
      `- **${dimension.label}**：${normalized(dimension)}（${dimension.score}/${dimension.effective_full}）—— ${dimension.comment}`,
    );
  }
  if (doc.risks.length > 0) {
    lines.push("", "## 风险预警", "");
    for (const risk of doc.risks) {
      lines.push(
        `- ${risk.label}（${LEVEL_LABEL[risk.level] ?? risk.level}）：${risk.evidence}`,
      );
    }
  }
  if (result.narrative) {
    lines.push("", "## 诊断结论", "", result.narrative.summary, "");
    for (const action of result.narrative.actions) {
      lines.push(
        `1. **${action.title}**（${action.evidence}）→ ${action.suggestion}`,
      );
    }
  }
  lines.push(
    "",
    "## 近期作品",
    "",
    "| 标题 | 点赞 | 评论 | 分享 | 收藏 |",
    "| --- | --- | --- | --- | --- |",
  );
  for (const work of doc.works) {
    lines.push(
      `| ${work.recommended ? "★ " : ""}${work.title || "（无标题）"} | ${work.digg} | ${work.comment} | ${work.share} | ${work.collect} |`,
    );
  }
  lines.push("", `> 由众墅之家账号诊断生成 · ${new Date().toLocaleString()}`);
  return lines.join("\n");
}

function errorCode(cause: unknown): string | undefined {
  if (typeof cause !== "object" || cause === null) return undefined;
  const code = (cause as { code?: unknown }).code;
  return typeof code === "string" ? code : undefined;
}

type Recovery = {
  key: string;
  fingerprint: string;
  maxCredits: number;
  taskId?: string;
  reportId?: string;
};

function readRecovery(storageKey: string): Recovery | null {
  try {
    const value = JSON.parse(
      localStorage.getItem(storageKey) ?? "null",
    ) as Recovery | null;
    if (
      !value ||
      typeof value.key !== "string" ||
      typeof value.fingerprint !== "string" ||
      typeof value.maxCredits !== "number"
    )
      return null;
    if (value.taskId !== undefined && typeof value.taskId !== "string")
      return null;
    if (value.reportId !== undefined && typeof value.reportId !== "string")
      return null;
    return value;
  } catch {
    return null;
  }
}

async function inputFingerprint(value: string): Promise<string> {
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(value),
  );
  return Array.from(new Uint8Array(bytes), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

function EvidenceView({
  reportId,
  snapshotVersion,
  evidenceId,
  hasPng,
  generation,
  onRevoked,
}: {
  reportId: string;
  snapshotVersion: number;
  evidenceId: string;
  hasPng: boolean;
  generation: number;
  onRevoked: (
    reportId: string,
    snapshotVersion: number,
    generation: number,
  ) => void;
}) {
  const [evidence, setEvidence] = useState<AccountDiagnosisV2Evidence | null>(
    null,
  );
  const [image, setImage] = useState<string | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    let url: string | null = null;
    const controller = new AbortController();
    setEvidence(null);
    setImage(null);
    setError("");
    void (async () => {
      try {
        const detail = await getAccountDiagnosisV2Evidence(
          reportId,
          evidenceId,
          snapshotVersion,
          controller.signal,
        );
        if (!active) return;
        if (
          detail.reportId !== reportId ||
          detail.snapshotVersion !== snapshotVersion ||
          detail.evidence.evidenceId !== evidenceId
        )
          throw new Error("证据版本不匹配。");
        setEvidence(detail);
        if (hasPng && detail.evidence.peerProvenance?.hasSnapshotPng) {
          const blob = await getAccountDiagnosisV2EvidencePng(
            reportId,
            evidenceId,
            snapshotVersion,
            controller.signal,
          );
          if (!active) return;
          url = URL.createObjectURL(blob);
          setImage(url);
        }
      } catch (cause) {
        if (active) {
          const status = (cause as { status?: number })?.status;
          if (
            status === 401 ||
            status === 403 ||
            (status === 404 &&
              errorCode(cause) === "ACCOUNT_DIAGNOSIS_REPORT_NOT_FOUND")
          ) {
            onRevoked(reportId, snapshotVersion, generation);
            return;
          }
          setEvidence(null);
          setImage(null);
          setError(cause instanceof Error ? cause.message : "证据读取失败。");
        }
      }
    })();
    return () => {
      active = false;
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [reportId, snapshotVersion, evidenceId, hasPng, generation, onRevoked]);
  return (
    <div>
      {error ? <p role="alert">{error}</p> : null}
      {evidence ? (
        <p>
          证据状态：{evidence.evidence.status}；覆盖字段：
          {evidence.evidence.coveredFields.join("、") || "无"}
        </p>
      ) : null}
      {image ? <img src={image} alt="证据原帧" /> : null}
      {evidence && !hasPng ? <p>当前证据没有原帧。</p> : null}
    </div>
  );
}

export function AccountDiagnosisPage() {
  const { user, requireLogin, review, navigate } = useStudio();
  const [sessionEnded, setSessionEnded] = useState(false);
  const [recheck, setRecheck] = useState(0);
  useEffect(() => {
    // 账号切换时重置失效状态，并重新绑定本次会话监听。
    void user?.id;
    void user?.role;
    setSessionEnded(false);
    const end = () => setSessionEnded(true);
    const events = [
      SESSION_EXPIRED_EVENT,
      CUSTOMER_SESSION_EXPIRED_EVENT,
      CUSTOMER_SESSION_REPLACED_EVENT,
      CUSTOMER_SESSION_REVOKED_EVENT,
    ];
    for (const event of events) window.addEventListener(event, end);
    return () => {
      for (const event of events) window.removeEventListener(event, end);
    };
  }, [user?.id, user?.role]);
  if (sessionEnded)
    return (
      <section>
        <p role="alert">登录状态已变化，请重新登录。</p>
        <Button onClick={() => navigate("workbench")}>返回工作台</Button>
      </section>
    );
  const scope = `${user?.id ?? ""}:${user?.role ?? ""}:${Boolean(requireLogin)}:${review}`;
  return (
    <AccountDiagnosisContent
      key={`${scope}:${recheck}`}
      scope={scope}
      canRecover={Boolean(user?.id) && !requireLogin && !review}
      onRecheck={() => setRecheck((value) => value + 1)}
    />
  );
}

function AccountDiagnosisContent({
  scope,
  canRecover,
  onRecheck,
}: {
  scope: string;
  canRecover: boolean;
  onRecheck: () => void;
}) {
  const { requireLogin, review, notify, navigate, customerAccount, state } =
    useStudio();
  const storageKey = `account-diagnosis-v2:${scope}`;
  const mounted = useRef(true);
  const submitController = useRef<AbortController | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      submitController.current?.abort();
    };
  }, []);
  const [input, setInput] = useState(state.accountDiagnosisInput ?? "");
  const [availability, setAvailability] =
    useState<AccountDiagnosisAvailability | null>(null);
  const [result, setResult] = useState<AccountDiagnosisResult | null>(null);
  const [quote, setQuote] = useState<AccountDiagnosisV2Quote | null>(null);
  const [task, setTask] = useState<AccountDiagnosisV2Task | null>(null);
  const [v2Report, setV2Report] = useState<AccountDiagnosisV2Report | null>(
    null,
  );
  const [reportRevision, setReportRevision] = useState(0);
  const reportGeneration = useRef(0);
  const currentReport = useRef(v2Report);
  currentReport.current = v2Report;
  const [preparing, setPreparing] = useState(false);
  const [recovery, setRecovery] = useState<Recovery | null>(() =>
    canRecover ? readRecovery(storageKey) : null,
  );
  const recoveryRef = useRef(recovery);
  const [checkingRecovery, setCheckingRecovery] = useState(
    Boolean(recovery && !recovery.taskId),
  );
  const [recoveryBlocked, setRecoveryBlocked] = useState(false);
  const [selectedEvidence, setSelectedEvidence] = useState<string | null>(null);
  const saveRecovery = useCallback(
    (next: Recovery) => {
      localStorage.setItem(storageKey, JSON.stringify(next));
      recoveryRef.current = next;
      setRecovery(next);
    },
    [storageKey],
  );
  const [history, setHistory] = useState<AccountDiagnosisHistoryItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [rechargeOpen, setRechargeOpen] = useState(false);
  const clearRevokedReport = useCallback(() => {
    reportGeneration.current += 1;
    setTask(null);
    setV2Report(null);
    setSelectedEvidence(null);
    setPreparing(false);
    setRecoveryBlocked(true);
    setError("当前账号无权查看该报告或报告已变更。");
  }, []);
  const revokeEvidenceReport = useCallback(
    (reportId: string, snapshotVersion: number, generation: number) => {
      const report = currentReport.current;
      if (
        !mounted.current ||
        generation !== reportGeneration.current ||
        report?.reportId !== reportId ||
        report.snapshotVersion !== snapshotVersion
      )
        return;
      clearRevokedReport();
    },
    [clearRevokedReport],
  );

  const refreshAvailability = useCallback(async () => {
    try {
      const entry = await getAccountDiagnosisEntryAvailability();
      if (!mounted.current) return;
      setAvailability(entry.version === 2 ? entry.quote : entry.availability);
      setQuote(entry.version === 2 ? entry.quote : null);
    } catch {
      // 可用状态读取失败不阻塞输入；真正的门禁由服务端在提交时给出。
    }
  }, []);

  const refreshHistory = useCallback(async () => {
    try {
      const items = (await listAccountDiagnoses()).items;
      if (mounted.current) setHistory(items);
    } catch {
      // 历史列表是辅助信息，失败时保持上一次结果。
    }
  }, []);

  useEffect(() => {
    void refreshAvailability();
    void refreshHistory();
  }, [refreshAvailability, refreshHistory]);

  useEffect(() => {
    const saved = recoveryRef.current;
    if (!canRecover || !saved) return;
    const controller = new AbortController();
    void (async () => {
      let lookingUp = !saved.taskId;
      try {
        let taskId = saved.taskId;
        let reportId = saved.reportId;
        if (!taskId) {
          const found = await lookupAccountDiagnosisV2Task(
            saved.key,
            controller.signal,
          );
          if (!mounted.current || controller.signal.aborted) return;
          saveRecovery({
            ...saved,
            taskId: found.taskId,
            reportId: found.reportId,
          });
          taskId = found.taskId;
          reportId = found.reportId;
        }
        lookingUp = false;
        const next = await getAccountDiagnosisV2Task(taskId, controller.signal);
        if (next.taskId !== taskId || (reportId && next.reportId !== reportId))
          throw new Error("任务身份不匹配。");
        if (mounted.current && !controller.signal.aborted) setTask(next);
      } catch (cause) {
        if (
          mounted.current &&
          !controller.signal.aborted &&
          !(lookingUp && (cause as { status?: number })?.status === 404)
        ) {
          setRecoveryBlocked(true);
          setError(cause instanceof Error ? cause.message : "任务读取失败。");
        }
      } finally {
        if (mounted.current && !controller.signal.aborted)
          setCheckingRecovery(false);
      }
    })();
    return () => controller.abort();
  }, [canRecover, saveRecovery]);

  useEffect(() => {
    void reportRevision;
    if (!task) return;
    let active = true;
    const generation = reportGeneration.current;
    const controller = new AbortController();
    const running = task.status === "QUEUED" || task.status === "RUNNING";
    const timer = window.setTimeout(
      async () => {
        try {
          if (running) {
            const next = await getAccountDiagnosisV2Task(
              task.taskId,
              controller.signal,
            );
            if (next.taskId !== task.taskId || next.reportId !== task.reportId)
              throw new Error("任务身份不匹配。");
            if (active && generation === reportGeneration.current) {
              setError("");
              setTask(next);
            }
          } else if (task.reportAvailable) {
            const report = await getAccountDiagnosisV2Report(
              task.reportId,
              controller.signal,
            );
            if (report.reportId !== task.reportId)
              throw new Error("报告身份不匹配。");
            if (active && generation === reportGeneration.current)
              setV2Report(report);
          }
        } catch (cause) {
          if (active && generation === reportGeneration.current) {
            setError(cause instanceof Error ? cause.message : "报告读取失败。");
            const status = (cause as { status?: number })?.status;
            if (status === 401 || status === 403 || status === 404) {
              setTask(null);
              setV2Report(null);
              setSelectedEvidence(null);
              setRecoveryBlocked(true);
            } else if (running) setTask({ ...task });
          }
        }
      },
      running ? 1500 : 0,
    );
    return () => {
      active = false;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [task, reportRevision]);

  const pending = task?.status === "QUEUED" || task?.status === "RUNNING";

  async function submit() {
    const value = input.trim();
    if (!value) {
      setError("请粘贴抖音账号主页链接或输入抖音号。");
      return;
    }
    if (requireLogin) {
      requireLogin();
      return;
    }
    if (review) {
      notify("审核示例不执行真实诊断。");
      return;
    }
    setLoading(true);
    setError("");
    const controller = new AbortController();
    submitController.current = controller;
    try {
      let submissionQuote = quote;
      if (availability === null) {
        const entry = await getAccountDiagnosisEntryAvailability();
        if (!mounted.current) return;
        setAvailability(entry.version === 2 ? entry.quote : entry.availability);
        submissionQuote = entry.version === 2 ? entry.quote : null;
        setQuote(submissionQuote);
      }
      if (submissionQuote) {
        const maxCredits = submissionQuote.freeQuota
          ? 0
          : submissionQuote.priceCredits;
        if (maxCredits == null)
          throw new Error("诊断报价暂不可用，请稍后重试。");
        if (!canRecover) throw new Error("请先登录后再诊断。");
        const fingerprint = await inputFingerprint(value);
        if (!mounted.current) return;
        let saved = recoveryRef.current;
        if (saved?.taskId) throw new Error("请先选择新任务。");
        if (saved && saved.fingerprint !== fingerprint)
          throw new Error("存在未确认的诊断，请输入原账号核对。");
        if (!saved) {
          saved = { fingerprint, key: crypto.randomUUID(), maxCredits };
          saveRecovery(saved);
        }
        const next = await createAccountDiagnosisV2Task(
          { input: value, maxCredits: saved.maxCredits },
          saved.key,
          controller.signal,
        );
        if (!mounted.current) return;
        saveRecovery({
          ...saved,
          taskId: next.taskId,
          reportId: next.reportId,
        });
        setResult(null);
        setV2Report(null);
        setTask(next);
        return;
      }
      const next = await createAccountDiagnosis(value);
      setTask(null);
      setV2Report(null);
      setResult(next);
      await refreshAvailability();
      await refreshHistory();
    } catch (cause) {
      if (!mounted.current) return;
      const status = (cause as { status?: number })?.status;
      if (status === 401 || status === 403) {
        clearRevokedReport();
        return;
      }
      const code = errorCode(cause);
      const message =
        cause instanceof Error ? cause.message : "账号诊断失败，请稍后重试。";
      setError(message);
      // 会员门禁与积分不足都直接弹充值：不让用户自己去钱包里找入口。
      if (
        code === "ACCOUNT_DIAGNOSIS_MEMBER_REQUIRED" ||
        code === "INSUFFICIENT_CREDITS"
      ) {
        setRechargeOpen(true);
      }
    } finally {
      if (submitController.current === controller)
        submitController.current = null;
      if (mounted.current) setLoading(false);
    }
  }

  async function openHistory(item: AccountDiagnosisHistoryItem) {
    if (item.status !== "SUCCEEDED") return;
    reportGeneration.current += 1;
    const generation = reportGeneration.current;
    setPreparing(false);
    setTask(null);
    try {
      const report = await getAccountDiagnosis(item.id);
      if (!mounted.current || generation !== reportGeneration.current) return;
      setResult(report);
      setV2Report(null);
      setTask(null);
      setError("");
    } catch (cause) {
      if (!mounted.current || generation !== reportGeneration.current) return;
      setError(cause instanceof Error ? cause.message : "报告读取失败。");
    }
  }

  async function prepareCreation(
    kind: "topic" | "reference",
    itemId: string,
    title: string,
  ) {
    if (!v2Report || preparing) return;
    const generation = reportGeneration.current;
    setPreparing(true);
    setError("");
    try {
      const draft = await prepareDiagnosisCreationDraft({
        draftId: crypto.randomUUID(),
        reportId: v2Report.reportId,
        snapshotVersion: v2Report.snapshotVersion,
        kind,
        itemId,
        materialIds: [],
      });
      if (!mounted.current || generation !== reportGeneration.current) return;
      const common = {
        actorId: draft.actorId,
        draftId: draft.draftId,
        expiresAt: draft.expiresAt,
        cancel: cancelDiagnosisCreationDraft,
      };
      if (kind === "reference" && draft.reference) {
        navigate("workbench", {
          diagnosisCreationIntent: {
            ...common,
            ...draft.reference,
            kind,
            title,
          },
        });
      } else if (kind === "topic" && draft.topic) {
        const identify = {
          actorId: draft.actorId,
          reportId: draft.selection.reportId,
          snapshotVersion: draft.selection.snapshotVersion,
        };
        navigate("workbench", {
          diagnosisCreationIntent: {
            ...common,
            kind,
            brief: {
              ...draft.topic,
              ...identify,
              evidenceRefs: draft.topic.evidenceRefs ?? [],
            },
            confirm: async (draftId) => {
              const confirmed = await confirmDiagnosisTopic(draftId);
              return {
                ...confirmed,
                evidenceRefs: confirmed.evidenceRefs ?? [],
              };
            },
          },
        });
      }
    } catch (cause) {
      if (!mounted.current || generation !== reportGeneration.current) return;
      setError(cause instanceof Error ? cause.message : "创作草稿准备失败。");
    } finally {
      if (mounted.current && generation === reportGeneration.current)
        setPreparing(false);
    }
  }

  async function copyWorkLink(awemeId: string) {
    const url = `https://www.douyin.com/video/${awemeId}`;
    try {
      await navigator.clipboard.writeText(url);
      notify("已复制视频链接，去工作台粘贴即可拆解。");
    } catch {
      notify(url);
    }
  }

  function startReplica(awemeId: string, title: string) {
    // 一键拆解：把作品链接作为直达意图带进工作台，由工作台自动发起复刻导入。
    navigate("workbench", {
      replicateIntentLink: `https://www.douyin.com/video/${awemeId}`,
    });
    notify(`正在工作台发起拆解：${title.slice(0, 20) || "选中作品"}`);
  }

  function exportReport() {
    if (!result) return;
    const markdown = buildReportMarkdown(result);
    const blob = new Blob([markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    const nickname = result.report?.account.nickname ?? "账号";
    anchor.href = url;
    anchor.download = `账号诊断-${nickname}-${new Date().toISOString().slice(0, 10)}.md`;
    anchor.click();
    URL.revokeObjectURL(url);
    notify("报告已导出为 Markdown。");
  }

  const reportDoc = result?.report ?? null;
  const narrative = result?.narrative ?? null;

  const reportAccountId = reportDoc?.account.secUserId;
  const scoreTrend = useMemo(() => {
    // 钱包共享的历史可能来自多个账号，趋势只跟随正在查看的报告。
    if (!reportAccountId) return [];
    const points = history
      .filter(
        (item) =>
          item.status === "SUCCEEDED" &&
          item.score !== null &&
          item.account?.secUserId === reportAccountId,
      )
      .map((item) => ({
        score: item.score as number,
        label: item.createdAt ?? "",
      }))
      .reverse();
    return points;
  }, [history, reportAccountId]);

  const availabilityText = useMemo(() => {
    if (!availability) return null;
    if (!availability.enabled) return "账号诊断暂未开放";
    if (availability.freeQuota) return "新用户首单免费";
    if (availability.member) {
      return `单次 ${availability.priceCredits ?? "—"} 积分`;
    }
    return "需先购买充值套餐";
  }, [availability]);

  return (
    <section className="studio-home diag-page">
      <h2 className="studio-home-page-title">账号诊断</h2>

      <div className="diag-intro">
        <p>
          粘贴你的抖音主页链接（或抖音号），系统会拉取主页与近期作品， 从
          <strong>
            基础画像、内容生产力、互动健康度、内容质量、内容趋势、粉丝质量
          </strong>
          六个维度打分，并给出优先修复清单。
        </p>
        {availabilityText ? (
          <span className="diag-availability">{availabilityText}</span>
        ) : null}
      </div>

      <div className="diag-input-row">
        <input
          aria-label="抖音账号链接或抖音号"
          placeholder="粘贴 https://www.douyin.com/user/... 或输入抖音号"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              !loading &&
              !pending &&
              !checkingRecovery &&
              !recoveryBlocked
            )
              void submit();
          }}
        />
        <Button
          variant="primary"
          disabled={loading || pending || checkingRecovery || recoveryBlocked}
          onClick={() => void submit()}
        >
          {loading || pending ? "正在诊断…" : "开始诊断"}
        </Button>
      </div>

      {loading ? (
        <p className="diag-status" role="status">
          正在拉取主页与近期作品并计算评分，通常 10 秒内完成…
        </p>
      ) : null}
      {error ? (
        <p className="diag-error" role="alert">
          {error}
        </p>
      ) : null}
      {recoveryBlocked ? (
        <Button onClick={onRecheck}>重新核对诊断</Button>
      ) : null}

      {pending ? <p role="status">诊断正在处理，完成后将显示报告。</p> : null}
      {recovery && !recovery.taskId ? (
        <p>上次提交尚未确认，请输入原账号重新核对。</p>
      ) : null}
      {recovery?.taskId && !pending && task ? (
        <Button
          onClick={() => {
            reportGeneration.current += 1;
            setPreparing(false);
            localStorage.removeItem(storageKey);
            recoveryRef.current = null;
            setRecovery(null);
            setTask(null);
            setV2Report(null);
            setSelectedEvidence(null);
            setError("");
          }}
        >
          新建诊断
        </Button>
      ) : null}
      {task && !pending && !task.reportAvailable ? (
        <p role="status">这次诊断未生成报告。</p>
      ) : null}
      {v2Report ? (
        <article className="diag-report">
          <h3>{v2Report.report.account.nickname || "账号诊断报告"}</h3>
          <Button
            onClick={() => {
              reportGeneration.current += 1;
              setPreparing(false);
              setSelectedEvidence(null);
              setV2Report(null);
              setError("");
              setReportRevision((value) => value + 1);
            }}
          >
            重新核对报告
          </Button>
          <p>
            综合评分 {v2Report.report.legacyScore.score} · 样本{" "}
            {v2Report.report.legacyScore.sample_size} 条
          </p>
          {v2Report.report.completeness !== "complete" ? (
            <p>当前报告仅包含已有证据支持的结果。</p>
          ) : null}
          {v2Report.report.missingReasons?.map((reason) => (
            <p key={reason}>{reason}</p>
          ))}
          <section>
            <h4>报告证据</h4>
            {v2Report.report.evidence?.length ? (
              v2Report.report.evidence.map((item) => (
                <div key={item.evidenceId}>
                  <button
                    type="button"
                    onClick={() => setSelectedEvidence(item.evidenceId)}
                  >
                    查看证据 {item.evidenceId}
                  </button>
                  {selectedEvidence === item.evidenceId ? (
                    <EvidenceView
                      key={`${v2Report.reportId}:${v2Report.snapshotVersion}:${item.evidenceId}`}
                      reportId={v2Report.reportId}
                      snapshotVersion={v2Report.snapshotVersion}
                      evidenceId={item.evidenceId}
                      hasPng={Boolean(item.peerProvenance?.hasSnapshotPng)}
                      generation={reportGeneration.current}
                      onRevoked={revokeEvidenceReport}
                    />
                  ) : null}
                </div>
              ))
            ) : (
              <p>当前报告没有可查看的证据。</p>
            )}
          </section>
          {v2Report.actionPlan?.actionCards.map((card) => (
            <section key={card.actionId}>
              <h4>{card.problem.text}</h4>
              <ul>
                {card.steps.map((step) => (
                  <li key={step}>{step}</li>
                ))}
              </ul>
              {card.references.map((reference) => (
                <Button
                  key={reference.evidenceRef}
                  disabled={preparing}
                  onClick={() =>
                    void prepareCreation(
                      "reference",
                      reference.evidenceRef,
                      card.problem.text,
                    )
                  }
                >
                  核对参考作品并准备拆解
                </Button>
              ))}
            </section>
          ))}
          {v2Report.report.modules.topics.data?.map((topic) => (
            <section key={topic.topicId}>
              <h4>{topic.titleCandidates[0]}</h4>
              <p>{topic.opening}</p>
              <Button
                disabled={preparing}
                onClick={() =>
                  void prepareCreation(
                    "topic",
                    topic.topicId,
                    topic.titleCandidates[0],
                  )
                }
              >
                使用此选题
              </Button>
            </section>
          ))}
        </article>
      ) : null}

      {reportDoc ? (
        <article className="diag-report">
          <header className="diag-report-head">
            <div className="diag-account">
              {reportDoc.account.avatarUrl ? (
                <img src={reportDoc.account.avatarUrl} alt="" />
              ) : (
                <span className="diag-account-fallback" aria-hidden="true">
                  {reportDoc.account.nickname.slice(0, 1) || "账"}
                </span>
              )}
              <div>
                <h3>{reportDoc.account.nickname || "未命名账号"}</h3>
                <p>
                  {reportDoc.account.uniqueId
                    ? `@${reportDoc.account.uniqueId}`
                    : ""}
                  {reportDoc.account.uniqueId ? " · " : ""}
                  粉丝 {formatCount(reportDoc.account.followerCount)} · 作品{" "}
                  {formatCount(reportDoc.account.awemeCount)}
                </p>
              </div>
            </div>
            <div className="diag-score-wrap">
              <DimensionRadar dimensions={reportDoc.dimensions} />
              <div
                className={`diag-score ${RATING_CLASS[reportDoc.rating] ?? ""}`}
              >
                <strong>{reportDoc.score}</strong>
                <span>
                  {reportDoc.rating} · {reportDoc.tier_label}
                </span>
              </div>
            </div>
          </header>

          <div className="diag-meta">
            <span>
              {reportDoc.data_level === "L2"
                ? "播放口径（L2）"
                : "公开互动口径（L1）"}
            </span>
            <span>样本 {reportDoc.sample_size} 条</span>
            {reportDoc.l2?.avgFinishRate !== null &&
            reportDoc.l2?.avgFinishRate !== undefined ? (
              <span>平均完播率 {reportDoc.l2.avgFinishRate}%</span>
            ) : null}
            {reportDoc.l2?.avgInteractRate !== null &&
            reportDoc.l2?.avgInteractRate !== undefined ? (
              <span>平均互动率 {reportDoc.l2.avgInteractRate}%</span>
            ) : null}
            {result?.isFree ? <span>本次免费</span> : null}
            {result?.cached ? <span>24 小时内缓存</span> : null}
            {reportDoc.low_confidence ? (
              <span className="diag-low-confidence">
                样本偏少，结论置信度有限
              </span>
            ) : null}
          </div>

          <section className="diag-dimensions">
            {reportDoc.dimensions.map((dimension) => {
              const value = normalized(dimension);
              return (
                <div className="diag-dimension" key={dimension.key}>
                  <div className="diag-dimension-head">
                    <span>{dimension.label}</span>
                    <strong>{value}</strong>
                  </div>
                  <div className="diag-bar" aria-hidden="true">
                    <i style={{ width: `${Math.min(100, value)}%` }} />
                  </div>
                  <p className="diag-dimension-comment">{dimension.comment}</p>
                  <ul>
                    {dimension.sub_scores
                      .filter((sub) => sub.counted)
                      .map((sub) => (
                        <li key={sub.key}>
                          <span>{sub.label}</span>
                          <em>
                            {sub.score}/{sub.full}
                          </em>
                          <small>{sub.detail}</small>
                        </li>
                      ))}
                  </ul>
                </div>
              );
            })}
          </section>

          {reportDoc.risks.length > 0 ? (
            <section className="diag-risks">
              <h4>风险预警</h4>
              <ul>
                {reportDoc.risks.map((risk) => (
                  <li key={risk.kind} className={`is-${risk.level}`}>
                    <strong>
                      {risk.label} · {LEVEL_LABEL[risk.level] ?? risk.level}
                    </strong>
                    <span>{risk.evidence}</span>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {narrative ? (
            <section className="diag-narrative">
              <h4>诊断结论</h4>
              <p>{narrative.summary}</p>
              {/* 有行动卡时不再渲染旧版 actions 清单，避免同内容双入口 */}
              {!reportDoc.actionCards?.length &&
              narrative.actions.length > 0 ? (
                <ol className="diag-actions">
                  {narrative.actions.map((action) => (
                    <li
                      key={`${action.dimension}-${action.title}-${action.evidence}`}
                    >
                      <strong>{action.title}</strong>
                      <span>{action.evidence}</span>
                      <p>{action.suggestion}</p>
                    </li>
                  ))}
                </ol>
              ) : null}
            </section>
          ) : null}

          <section className="diag-works">
            <div className="diag-section-head">
              <h4>近期作品</h4>
              <div className="diag-section-actions">
                <Button variant="quiet" onClick={exportReport}>
                  导出报告
                </Button>
                <Button variant="quiet" onClick={() => navigate("workbench")}>
                  去工作台拆解
                </Button>
              </div>
            </div>
            <table>
              <thead>
                <tr>
                  <th>标题</th>
                  <th>点赞</th>
                  <th>评论</th>
                  <th>分享</th>
                  <th>收藏</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {reportDoc.works.map((work) => (
                  <tr key={work.awemeId}>
                    <td>
                      {work.recommended ? (
                        <span className="diag-recommend">建议复刻</span>
                      ) : null}
                      {work.title || "（无标题）"}
                    </td>
                    <td>{formatCount(work.digg)}</td>
                    <td>{formatCount(work.comment)}</td>
                    <td>{formatCount(work.share)}</td>
                    <td>{formatCount(work.collect)}</td>
                    <td>
                      {work.recommended ? (
                        <Button
                          variant="quiet"
                          onClick={() => startReplica(work.awemeId, work.title)}
                        >
                          一键拆解
                        </Button>
                      ) : null}
                      <Button
                        variant="quiet"
                        onClick={() => void copyWorkLink(work.awemeId)}
                      >
                        复制链接
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>

          {(reportDoc.referenceWorks ?? []).length > 0 ? (
            <section className="diag-refs">
              <h4>同赛道参考爆款</h4>
              <p className="diag-section-sub">
                从已上架爆款池按标题相似度与热度挑选；「一键拆解」带链接直达工作台自动发起复刻导入。
              </p>
              <div className="ref-list">
                {(reportDoc.referenceWorks ?? []).map((ref) => (
                  <div className="ref-item" key={ref.videoId}>
                    <div className="ref-score">参考分 {ref.score}</div>
                    <div className="ref-title2" title={ref.title}>
                      {ref.title || "（无标题）"}
                    </div>
                    <div className="ref-author">
                      @{ref.author || "未知"} · 赞 {formatCount(ref.likes)}
                    </div>
                    <Button
                      variant="quiet"
                      onClick={() =>
                        startReplica(ref.videoId, ref.title || "参考爆款")
                      }
                    >
                      一键拆解
                    </Button>
                  </div>
                ))}
              </div>
            </section>
          ) : null}

          {(reportDoc.actionCards ?? []).length > 0 ? (
            <section className="diag-action-cards">
              <h4>优先修复行动卡</h4>
              <p className="diag-section-sub">
                按「影响面 ×
                执行难度」排序；每条含数据锚点、归因、分步做法与下次诊断的验收指标。勾选「已执行」只影响本机记录，下次诊断自动按指标核对修复情况。
              </p>
              {(reportDoc.actionCards ?? []).map((card) => {
                const doneKey = `diag-action-done:${result?.id}:${card.key}`;
                return (
                  <article
                    key={card.key}
                    className={`diag-action-card ${card.priority.toLowerCase()}`}
                  >
                    <div className="action-head">
                      <span className="prio">
                        {card.priority}
                        {card.priority === "P0"
                          ? " · 本周必做"
                          : card.priority === "P1"
                            ? " · 两周内"
                            : " · 顺手改"}
                      </span>
                      <h5>{card.title}</h5>
                      <span className="dim-tag">{card.dimension}</span>
                      {card.generatedBy === "llm" ? (
                        <span className="gen-tag">AI 定制</span>
                      ) : null}
                    </div>
                    <p className="problem">{card.problem}</p>
                    {card.evidence.length > 0 ? (
                      <ul className="evidence">
                        {card.evidence.map((item) => (
                          <li key={item}>{item}</li>
                        ))}
                      </ul>
                    ) : null}
                    {card.selfChecks.length > 0 ? (
                      <ul className="self-checks">
                        {card.selfChecks.map((item) => (
                          <li key={item}>{item}</li>
                        ))}
                      </ul>
                    ) : null}
                    <ol className="steps">
                      {card.steps.map((step) => (
                        <li key={`${card.key}-step-${step.slice(0, 24)}`}>
                          {step}
                        </li>
                      ))}
                    </ol>
                    {card.beforeAfter.map((pair) => (
                      <div
                        className="ba"
                        key={`${card.key}-ba-${pair.before.slice(0, 12)}`}
                      >
                        <div className="before">
                          <span className="tag">BEFORE · 现在的做法</span>
                          {pair.before}
                        </div>
                        <div className="after">
                          <span className="tag">AFTER · 改成</span>
                          {pair.after}
                        </div>
                      </div>
                    ))}
                    <p className="target">{card.target}</p>
                    <label className="done-chk">
                      <input
                        type="checkbox"
                        defaultChecked={localStorage.getItem(doneKey) === "1"}
                        onChange={(event) => {
                          localStorage.setItem(
                            doneKey,
                            event.target.checked ? "1" : "0",
                          );
                        }}
                      />
                      已执行（下次诊断自动核对）
                    </label>
                  </article>
                );
              })}
            </section>
          ) : null}

          {(reportDoc.priorReview ?? []).length > 0 ? (
            <section className="diag-review">
              <h4>上次修复回顾</h4>
              <ul className="review">
                {(reportDoc.priorReview ?? []).map((item) => (
                  <li
                    key={item.title}
                    className={
                      item.status === "fixed"
                        ? "ok"
                        : item.status === "worse"
                          ? "warn"
                          : ""
                    }
                  >
                    <span className="ic">
                      {item.status === "fixed"
                        ? "✓"
                        : item.status === "worse"
                          ? "△"
                          : item.status === "manual"
                            ? "✎"
                            : "○"}
                    </span>
                    <span>
                      <b>{item.title}</b>
                      <span className="meta2">{item.note}</span>
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {(reportDoc.calendar ?? []).length > 0 ? (
            <section className="diag-calendar">
              {(reportDoc.calendar ?? []).map((week) => (
                <div key={week.label}>
                  <h4>{week.label}</h4>
                  <div className="cal">
                    {["一", "二", "三", "四", "五", "六", "日"].map((wd) => (
                      <div className="wd" key={`${week.label}-wd-${wd}`}>
                        {wd}
                      </div>
                    ))}
                    {week.days.map((day) => (
                      <div className="cell" key={day.date}>
                        <div className="day">{day.date.slice(5)}</div>
                        <div className={day.rest ? "task rest" : "task"}>
                          {day.task}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </section>
          ) : null}
        </article>
      ) : null}

      {scoreTrend.length >= 2 ? (
        <section className="diag-history">
          <h4>评分趋势</h4>
          <ScoreTrend points={scoreTrend} />
        </section>
      ) : null}

      {history.length > 0 ? (
        <section className="diag-history">
          <h4>诊断历史</h4>
          <ul>
            {history.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  onClick={() => void openHistory(item)}
                  disabled={item.status !== "SUCCEEDED"}
                >
                  <span>{item.account?.nickname || "账号"}</span>
                  <em>{item.score ?? "—"} 分</em>
                  <small>{item.rating ?? item.status}</small>
                </button>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {customerAccount ? (
        <CustomerRechargeDialog
          isOpen={rechargeOpen}
          onClose={() => setRechargeOpen(false)}
          onOrderCreated={() => {
            // 建单后仍需展示二维码并等待到账，支付窗口只能在到账或主动关闭时收起。
            void refreshAvailability();
          }}
          onPaid={() => {
            setRechargeOpen(false);
            notify("充值到账，可以继续诊断了。");
            void refreshAvailability();
          }}
          onSessionExpired={customerAccount.onSessionExpired}
          store={customerAccount.store}
        />
      ) : null}
    </section>
  );
}
