import { useCallback, useEffect, useState } from "react";
import {
  type AdminReplicaPipelineItem,
  type AdminReplicaPipelines,
  forceCancelAdminReplicaPipeline,
  listAdminReplicaPipelines,
} from "../api.admin";
import { PageBanner } from "./ui/PageBanner";
import { StatusBadge } from "./ui/StatusBadge";
import { useAutoRefresh } from "./ui/useAutoRefresh";

/**
 * 管理端「一键复刻任务」：全站编排任务监控与异常强终入口。
 *
 * 按状态筛选与关键词检索展示主任务、待人工动作与失败码；
 * 对卡死在非终态的任务，管理员可触发受审计保护的强制终止。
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

const AWAITING_LABELS: Record<string, string> = {
  storyboard_review: "待确认分镜",
  first_frame_choice: "待选首帧",
  confirm_quote: "待确认费用",
};

const TERMINAL_STATUSES = new Set([
  "DELIVERED",
  "DELIVERED_PARTIAL",
  "FAILED",
  "CANCELLED",
  "EXPIRED",
]);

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

function statusTone(status: string): "good" | "danger" | "warn" | "neutral" {
  if (status === "DELIVERED" || status === "DELIVERED_PARTIAL") return "good";
  if (status === "FAILED") return "danger";
  if (status === "CANCELLED" || status === "EXPIRED") return "neutral";
  if (status === "NEEDS_REVIEW" || status === "DRAINING") return "warn";
  return "neutral";
}

function ownerLabel(item: AdminReplicaPipelineItem): string {
  return item.ownerDisplayName || item.ownerUsername || item.ownerUserId;
}

export function ReplicaPipelinesPage({
  readOnly = false,
}: {
  readOnly?: boolean;
}) {
  const [data, setData] = useState<AdminReplicaPipelines | null>(null);
  const [status, setStatus] = useState("");
  const [keyword, setKeyword] = useState("");
  const [appliedKeyword, setAppliedKeyword] = useState("");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [cancellingId, setCancellingId] = useState<string | null>(null);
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

  const handleForceCancel = async (item: AdminReplicaPipelineItem) => {
    if (
      !window.confirm(
        `确定强制终止复刻任务「${item.title}」（${item.id}）吗？\n终止后将立即释放该客户的在途复刻名额，操作会写入管理员审计日志。`,
      )
    ) {
      return;
    }
    try {
      setCancellingId(item.id);
      setError("");
      await forceCancelAdminReplicaPipeline(item.id);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "强制终止复刻任务失败");
    } finally {
      setCancellingId(null);
    }
  };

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
          全站一键复刻主任务视图。失败原因列显示编排层记录的失败码；
          对卡死在非终态的任务，管理员可强制终止以释放客户在途名额（写审计日志）。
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
                  <th>失败原因</th>
                  <th>更新时间</th>
                  {!readOnly ? <th>操作</th> : null}
                </tr>
              </thead>
              <tbody>
                {data.items.map((item) => {
                  const awaitingLabel = item.awaitingAction
                    ? (AWAITING_LABELS[item.awaitingAction] ??
                      item.awaitingAction)
                    : null;
                  const canForceCancel =
                    !readOnly && !TERMINAL_STATUSES.has(item.status);
                  return (
                    <tr key={item.id}>
                      <td>
                        <strong>{item.title}</strong>
                        <small>{item.id}</small>
                      </td>
                      <td title={item.ownerUserId}>{ownerLabel(item)}</td>
                      <td>{item.platform}</td>
                      <td>
                        <StatusBadge tone={statusTone(item.status)}>
                          {STATUS_LABELS[item.status] ?? item.status}
                        </StatusBadge>
                        {awaitingLabel ? (
                          <StatusBadge tone="warn">{awaitingLabel}</StatusBadge>
                        ) : null}
                      </td>
                      <td>{item.stage}</td>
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
                      {!readOnly ? (
                        <td>
                          {canForceCancel ? (
                            <button
                              type="button"
                              disabled={cancellingId === item.id}
                              onClick={() => void handleForceCancel(item)}
                            >
                              {cancellingId === item.id
                                ? "终止中…"
                                : "强制终止"}
                            </button>
                          ) : (
                            "—"
                          )}
                        </td>
                      ) : null}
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
