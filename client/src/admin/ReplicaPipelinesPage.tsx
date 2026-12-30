import { useCallback, useEffect, useState } from "react";
import {
  type AdminReplicaPipelineItem,
  type AdminReplicaPipelines,
  listAdminReplicaPipelines,
} from "../api.admin";
import { PageBanner } from "./ui/PageBanner";
import { StatusBadge } from "./ui/StatusBadge";
import { useAutoRefresh } from "./ui/useAutoRefresh";

/**
 * 管理端「一键复刻任务」：全站编排任务只读列表。
 *
 * 编排层此前只有客户侧接口，管理端看不到全站任务卡在哪一步、哪天批量
 * 失败、失败集中在哪些阶段。这里按状态筛选与关键词检索展示主任务与
 * 失败码；对应的失败码说明在「告警总览」与失败率报告里。
 */
const STATUS_LABELS: Record<string, string> = {
  ENQUEUED: "排队中",
  IMPORTING: "导入素材",
  ANALYZING: "拆解分镜",
  SCRIPT_VERSIONING: "保存文案",
  FIRST_FRAMING: "准备首帧",
  COMPOSING: "合成提示词",
  AWAIT_CONFIRM: "待确认",
  GENERATING: "生成视频",
  NEEDS_REVIEW: "待核对",
  NEEDS_REVIEW_SETTLED: "待重生成",
  DRAINING: "收尾中",
  DELIVERED: "已交付",
  DELIVERED_PARTIAL: "部分交付",
  FAILED: "失败",
  CANCELLED: "已放弃",
  EXPIRED: "已过期",
};

const FILTER_STATUSES = [
  "FAILED",
  "DRAINING",
  "NEEDS_REVIEW",
  "NEEDS_REVIEW_SETTLED",
  "FIRST_FRAMING",
  "COMPOSING",
  "ANALYZING",
  "GENERATING",
  "AWAIT_CONFIRM",
  "DELIVERED",
  "DELIVERED_PARTIAL",
  "CANCELLED",
  "EXPIRED",
];

const PAGE_SIZE = 50;
// 与告警 first_frame_choice_pending 的时限一致：超过即标黄。
const LONG_WAIT_MINUTES = 120;

const NEEDS_ACTION_LABELS: Record<string, string> = {
  first_frame_choice: "待客户选首帧",
  storyboard_review: "待客户确认分镜",
  confirm_quote: "待客户确认费用",
};

function statusTone(
  item: AdminReplicaPipelineItem,
): "good" | "danger" | "warn" | "neutral" {
  const { status } = item;
  if (status === "DELIVERED" || status === "DELIVERED_PARTIAL") return "good";
  if (status === "FAILED") return "danger";
  if (status === "CANCELLED" || status === "EXPIRED") return "neutral";
  // 轮到客户操作的等待用黄色：看起来「在跑」其实已经停了。
  if (item.needsAction) return "warn";
  if (status === "NEEDS_REVIEW" || status === "DRAINING") return "warn";
  return "neutral";
}

function ownerLabel(item: AdminReplicaPipelineItem): string {
  return item.ownerDisplayName || item.ownerUsername || item.ownerUserId;
}

/** 首帧预算：付费与平台承担各用了几张、自动重试是否已叫停。还没出过图为「—」。 */
function firstFrameLabel(item: AdminReplicaPipelineItem): string {
  const frame = item.firstFrame;
  if (!frame) return "—";
  const { paidCandidateTasks: paid, freeCandidateTasks: free } = frame;
  if (!paid && !free) return "—";
  const parts = [`付费 ${paid} · 平台 ${free}`];
  // 当前连续命中 structuralRejections 张（遇复核带或通过即归零），不是累计数。
  if (frame.structuralRejections)
    parts.push(`连续结构性否决 ${frame.structuralRejections} 张`);
  if (frame.autoRetryStopped) parts.push("已停自动重试");
  return parts.join(" · ");
}

function firstFrameWait(
  item: AdminReplicaPipelineItem,
  now = Date.now(),
): { label: string; long: boolean } | null {
  const since = item.firstFrame?.awaitingChoiceSince;
  if (!since) return null;
  const elapsed = now - Date.parse(since);
  if (!Number.isFinite(elapsed) || elapsed < 0)
    return { label: "等客户选图", long: false };
  const minutes = Math.floor(elapsed / 60_000);
  const label =
    minutes < 1
      ? "等客户选图不到 1 分钟"
      : minutes < 60
        ? `等客户选图 ${minutes} 分钟`
        : `等客户选图 ${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
  return { label, long: minutes >= LONG_WAIT_MINUTES };
}

export function ReplicaPipelinesPage({
  readOnly: _readOnly = false,
}: {
  readOnly?: boolean;
}) {
  const [data, setData] = useState<AdminReplicaPipelines | null>(null);
  const [status, setStatus] = useState("");
  const [keyword, setKeyword] = useState("");
  const [appliedKeyword, setAppliedKeyword] = useState("");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      setLoading(true);
      setError("");
      setData(
        await listAdminReplicaPipelines({
          status: status || undefined,
          q: appliedKeyword || undefined,
          limit: PAGE_SIZE,
          offset,
        }),
      );
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "读取复刻任务失败");
    } finally {
      setLoading(false);
    }
  }, [status, appliedKeyword, offset]);

  useEffect(() => {
    void load();
  }, [load]);
  const { autoRefresh, toggleAutoRefresh } = useAutoRefresh(
    () => void load(),
    30_000,
    true,
  );

  const total = data?.total ?? 0;
  const hasNext = offset + PAGE_SIZE < total;
  const hasPrevious = offset > 0;

  return (
    <section
      className="admin-panel admin-replica-pipelines"
      aria-label="一键复刻任务"
    >
      <header>
        <p className="admin-hint">
          全站一键复刻主任务的只读视图。失败原因列显示编排层记录的失败码；
          失败码的处理建议见「告警总览」的失败率报告。「首帧」列给出付费与平台承担
          的候选张数，以及等客户选图已过多久（超过 2
          小时标黄）。任务详情与恢复操作
          仍走对应任务域（首帧核对、生成记录放弃入口）。
        </p>
        <button type="button" onClick={() => void load()} disabled={loading}>
          刷新
        </button>
        <button
          type="button"
          aria-pressed={autoRefresh}
          onClick={toggleAutoRefresh}
        >
          {autoRefresh ? "自动刷新：开（30 秒）" : "自动刷新：关"}
        </button>
      </header>
      <form
        className="admin-replica-pipelines__filters"
        onSubmit={(event) => {
          event.preventDefault();
          setOffset(0);
          setAppliedKeyword(keyword.trim());
        }}
      >
        <label>
          状态
          <select
            value={status}
            onChange={(event) => {
              setOffset(0);
              setStatus(event.target.value);
            }}
          >
            <option value="">全部状态</option>
            {FILTER_STATUSES.map((value) => (
              <option key={value} value={value}>
                {STATUS_LABELS[value] ?? value}
                {data?.statusCounts[value]
                  ? `（${data.statusCounts[value]}）`
                  : ""}
              </option>
            ))}
          </select>
        </label>
        <label>
          关键词
          <input
            type="search"
            value={keyword}
            placeholder="任务ID、账号、视频ID 或项目名"
            onChange={(event) => setKeyword(event.target.value)}
          />
        </label>
        <button type="submit">搜索</button>
      </form>
      {error ? <PageBanner tone="error">{error}</PageBanner> : null}
      {loading && !data ? (
        <p role="status">正在读取复刻任务…</p>
      ) : data ? (
        <>
          <p className="admin-hint">
            共 {total} 条{status || appliedKeyword ? "（已筛选）" : ""}
            {loading ? " · 刷新中…" : ""}
          </p>
          {data.items.length === 0 ? (
            <p>没有符合条件的复刻任务。</p>
          ) : (
            <table className="admin-replica-pipelines__table">
              <thead>
                <tr>
                  <th>任务</th>
                  <th>账号</th>
                  <th>平台</th>
                  <th>状态</th>
                  <th>阶段</th>
                  <th>首帧</th>
                  <th>失败原因</th>
                  <th>更新时间</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((item) => {
                  const wait = firstFrameWait(item);
                  return (
                    <tr key={item.id}>
                      <td>
                        <strong>{item.title}</strong>
                        <small>{item.id}</small>
                      </td>
                      <td title={item.ownerUserId}>{ownerLabel(item)}</td>
                      <td>{item.platform}</td>
                      <td>
                        <StatusBadge tone={statusTone(item)}>
                          {STATUS_LABELS[item.status] ?? item.status}
                        </StatusBadge>
                        {item.needsAction ? (
                          <small>
                            {NEEDS_ACTION_LABELS[item.needsAction] ??
                              item.needsAction}
                          </small>
                        ) : null}
                      </td>
                      <td>{item.stage}</td>
                      <td>
                        <span>{firstFrameLabel(item)}</span>
                        {wait ? (
                          <StatusBadge tone={wait.long ? "warn" : "neutral"}>
                            {wait.label}
                          </StatusBadge>
                        ) : null}
                      </td>
                      <td>
                        {item.failureCode ? (
                          <>
                            <code>{item.failureCode}</code>
                            {item.failureMessage ? (
                              <small>{item.failureMessage}</small>
                            ) : null}
                          </>
                        ) : (
                          "—"
                        )}
                      </td>
                      <td>{item.updatedAt}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          <div className="admin-replica-pipelines__pager">
            <button
              type="button"
              disabled={!hasPrevious || loading}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              上一页
            </button>
            <span>
              第 {Math.floor(offset / PAGE_SIZE) + 1} 页 · 共 {total} 条
            </span>
            <button
              type="button"
              disabled={!hasNext || loading}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              下一页
            </button>
          </div>
        </>
      ) : null}
    </section>
  );
}
