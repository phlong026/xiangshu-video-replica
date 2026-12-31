import { useCallback, useEffect, useRef, useState } from "react";
import { downloadGenerationRecordsCsv } from "../api";
import {
  type AdminGenerationRecord,
  type AdminGenerationRecordSummaryCards,
  createCustomerAdjustment,
  getAdminGenerationRecordSummary,
  getAdminGenerationRecords,
  getGenerationRecordContent,
  reconcileFirstFrameTask,
  retryGenerationRecord,
} from "../api.admin";
import { BatchCompensateDialog } from "./BatchCompensateDialog";
import { CopyDiagnosticReference } from "./CopyDiagnosticReference";
import { FailureDiagnostics } from "./FailureDiagnostics";
import { RecordCallsPanel } from "./RecordCallsPanel";
import { RecordThumbnail } from "./RecordThumbnail";
import { ConfirmDialog } from "./ui/ConfirmDialog";
import { DataTable } from "./ui/DataTable";
import { FilterBar } from "./ui/FilterBar";
import { PageBanner } from "./ui/PageBanner";
import { Pagination } from "./ui/Pagination";
import { useCan } from "./ui/permissions";
import { StatusBadge } from "./ui/StatusBadge";
import { TabBar } from "./ui/TabBar";
import {
  FAILURE_CATEGORY_LABELS,
  FAILURE_OWNER_LABELS,
  FAILURE_PHASE_LABELS,
  formatDateTime,
  formatFen,
  GENERATION_RECORD_TYPE_LABELS,
  GENERATION_STATUS_FILTERS,
  GENERATION_STATUS_LABELS,
  generationStatusGroupLabel,
  labelFrom,
  parseUtcTimestamp,
} from "./ui/vocabulary";

const PAGE_SIZE = 50;
// 只有 analysis_tasks 有失败阶段列，其他类型不该出现这个筛选项。
const ANALYSIS_RECORD_TYPE = "ANALYSIS";
// 首帧任务：只有"供应商提交结果未知"的行才可人工对账——服务端
// prepare_first_frame_reconcile 也只在 status='SUBMISSION_UNCERTAIN' 时放行，
// 其余状态一律 409 IMAGE_TASK_NOT_UNCERTAIN。前端按同一条件显示入口，
// 避免点开就是错。
const FIRST_FRAME_RECORD_TYPE = "FIRST_FRAME_IMAGE";
const SUBMISSION_UNCERTAIN = "SUBMISSION_UNCERTAIN";
// 一键重试仅支持视频任务（服务端 retry_generation_task 只覆盖 generation_tasks）。
const VIDEO_RECORD_TYPE = "VIDEO";
// 显示一键处理的失败终局：与服务端 _EXPLAINED_STATUSES 对齐——这些状态
// 会带失败分类/处理人/积分退回信息。
const FAILURE_STATUSES = new Set([
  "FAILED",
  SUBMISSION_UNCERTAIN,
  "UNKNOWN",
  "ARCHIVE_FAILED",
  "CANCELED",
  "CANCELLED",
]);
// 有产物可预览的记录类型里，视频类用 <video> 播放成片，其余用 <img> 展示
// 生成图（与服务端媒体端点的「有内容可读」类型一致）。
const VIDEO_PREVIEW_TYPES = new Set([VIDEO_RECORD_TYPE, "ORAL_VIDEO"]);

export function GenerationRecordsPage({
  initialStatus = "",
  initialRecordType = "",
  initialUsername = "",
  initialUserId = "",
  initialTaskRef = "",
  initialView = "records",
  onViewChange,
  readOnly = false,
  compact = false,
}: {
  initialStatus?: string;
  initialRecordType?: string;
  /** 客户详情「生成记录」页签带入的客户用户名（方案 P1 六页签）。 */
  initialUsername?: string;
  initialUserId?: string;
  initialTaskRef?: string;
  /** 左侧「失败诊断」入口进来时直接落在诊断视图，而不是失败状态的记录列表。 */
  initialView?: "records" | "diagnostics";
  /**
   * 外壳菜单已有「生成记录 / 失败诊断」两项时由外壳接管视图切换（页内不再
   * 渲染同名页签）；客户详情等嵌入场景不传，保留页内页签。
   */
  onViewChange?: (view: "records" | "diagnostics", taskId?: string) => void;
  readOnly?: boolean;
  /**
   * 精简版（客户详情「生成记录」页签）：已经限定为一位客户，所以不再显示账号筛选、
   * 客户列与顶部聚合卡片——这些在全局生成记录页才有意义。
   */
  compact?: boolean;
}) {
  // 权限点（T41）：补偿积分是资金操作（funds.write），导出是 export。
  const can = useCan();
  const canExport = can("export");
  const canCompensate = !readOnly && can("funds.write");
  const [items, setItems] = useState<AdminGenerationRecord[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [summary, setSummary] =
    useState<AdminGenerationRecordSummaryCards | null>(null);
  const [username, setUsername] = useState(initialUsername);
  const [projectName, setProjectName] = useState("");
  // 意图带来的单状态（如总览「失败任务」的 FAILED）归一到所属组：
  // 下拉只表达 5 组，单值会让 select 显示成空选项。
  const initialStatusGroup = initialStatus
    ? (GENERATION_STATUS_FILTERS.find(({ value }) =>
        value.split(",").includes(initialStatus),
      )?.value ?? initialStatus)
    : initialStatus;
  const [status, setStatus] = useState(initialStatusGroup);
  const [recordType, setRecordType] = useState(initialRecordType);
  const [failurePhase, setFailurePhase] = useState("");
  const [taskRef, setTaskRef] = useState(initialTaskRef);
  const [createdFrom, setCreatedFrom] = useState("");
  const [createdTo, setCreatedTo] = useState("");
  const [filters, setFilters] = useState({
    username: initialUsername,
    projectName: "",
    status,
    recordType: initialRecordType,
    failurePhase: "",
    taskRef: initialTaskRef,
    createdFrom: "",
    createdTo: "",
  });
  // 合并页签：诊断是同一页面的第二视图，跳转时把任务编号一起带过去。
  const [view, setView] = useState<"records" | "diagnostics">(initialView);
  const [diagnosticTaskId, setDiagnosticTaskId] = useState(
    initialView === "diagnostics" ? initialTaskRef : "",
  );
  function switchView(next: "records" | "diagnostics", taskId = "") {
    if (onViewChange) {
      onViewChange(next, taskId);
      return;
    }
    setDiagnosticTaskId(taskId);
    setView(next);
  }
  const [notice, setNotice] = useState("");
  // 详情抽屉（T33）：详情不再在表格行内展开，行高不随展开变化。
  const [drawerKey, setDrawerKey] = useState<string | null>(null);
  // 批量补偿：只勾选当前页的失败记录，换页 / 重新加载即清空。
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(new Set());
  const [batchOpen, setBatchOpen] = useState(false);
  // 首帧对账：确认框里只放"待处理的那一行"，避免把行对象散进多个状态。
  const [pendingReconcile, setPendingReconcile] =
    useState<AdminGenerationRecord | null>(null);
  const [reconcileBusy, setReconcileBusy] = useState(false);
  const [reconcileError, setReconcileError] = useState("");
  // 一键处理（方案 P1-4）：重试与补偿各自独立的确认框状态，互不干扰。
  const [pendingRetry, setPendingRetry] =
    useState<AdminGenerationRecord | null>(null);
  const [retryBusy, setRetryBusy] = useState(false);
  const [retryError, setRetryError] = useState("");
  const [pendingCompensation, setPendingCompensation] =
    useState<AdminGenerationRecord | null>(null);
  const [compensationBusy, setCompensationBusy] = useState(false);
  const [compensationError, setCompensationError] = useState("");
  const [compensationCredits, setCompensationCredits] = useState("");
  // 补偿的幂等键按「客户 + 记录 + 数量」指纹复用：内容没变的重试沿用同一键
  // （服务端重放不重复调账），运营改了数量则按新请求换键。
  const compensationRetryRef = useRef<{
    fingerprint: string;
    key: string;
  } | null>(null);
  // 一键重试同理：按「记录 + 原因」指纹保留幂等键，请求可能已提交但响应丢了时，
  // 运营再点一次确认沿用同一键，服务端才能按重放处理而不是回「不可重试」。
  // 只有拿到明确的成功结果才清掉。
  const retryKeyRef = useRef<{ fingerprint: string; key: string } | null>(null);
  // 展开过详情的记录行：第三方调用记录只在首次展开时懒加载，
  // 避免为一屏记录白拉一屏接口。
  const [openedDetails, setOpenedDetails] = useState<Set<string>>(new Set());
  const requestIdRef = useRef(0);
  // 预览层（P2-2「查看成片」）：content 是高敏读取（服务端每次查看都写
  // generation_record.content_view 审计），只在显式点击时拉取。url 为
  // object URL，关闭 / 切换记录 / 卸载时释放，避免泄漏。
  const [preview, setPreview] = useState<{
    record: AdminGenerationRecord;
    /** object URL；空串表示还在拉取中。 */
    url: string;
    /** 拉取失败的可读说明；非空即终态。 */
    error: string;
  } | null>(null);
  const previewGenerationRef = useRef(0);
  const previewUrlRef = useRef("");

  const loadRecords = useCallback(async () => {
    const requestId = requestIdRef.current + 1;
    requestIdRef.current = requestId;
    try {
      setLoading(true);
      setError("");
      setItems([]);
      setSelectedKeys(new Set());
      const query = {
        userId: initialUserId || undefined,
        username: filters.username || undefined,
        projectName: filters.projectName || undefined,
        status: filters.status || undefined,
        recordType: filters.recordType || undefined,
        failurePhase: filters.failurePhase || undefined,
        taskRef: filters.taskRef || undefined,
        createdFrom: filters.createdFrom || undefined,
        createdTo: filters.createdTo || undefined,
      };
      const [response, nextSummary] = await Promise.all([
        getAdminGenerationRecords({ limit: PAGE_SIZE, offset, ...query }),
        // 客户详情不显示聚合。独立页面聚合失败时仍展示列表，不能用 0 冒充。
        compact
          ? null
          : getAdminGenerationRecordSummary(query).catch(() => null),
      ]);
      if (requestId !== requestIdRef.current) {
        return;
      }
      setItems(response.items);
      setTotal(response.total);
      setSummary(nextSummary);
    } catch (cause) {
      if (requestId !== requestIdRef.current) {
        return;
      }
      setError(
        cause instanceof Error && cause.message
          ? `加载失败：${cause.message}`
          : "加载失败：未知错误",
      );
    } finally {
      if (requestId === requestIdRef.current) {
        setLoading(false);
      }
    }
  }, [compact, filters, offset, initialUserId]);

  useEffect(() => {
    void loadRecords();
  }, [loadRecords]);

  // Esc 关闭预览层：与 ConfirmDialog 同一键盘口径。
  // biome-ignore lint/correctness/useExhaustiveDependencies: closePreview 只读写 object URL ref 与 setState，引用等价稳定；开合由 preview 驱动。
  useEffect(() => {
    if (!preview) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") closePreview();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [preview]);

  // 卸载（切走页签 / 退出管理端）时释放未关闭的预览 object URL。
  useEffect(() => {
    return () => {
      if (previewUrlRef.current) URL.revokeObjectURL(previewUrlRef.current);
    };
  }, []);

  async function submitReconcile(reason: string) {
    if (!pendingReconcile || reconcileBusy) return;
    const target = pendingReconcile;
    setReconcileBusy(true);
    setReconcileError("");
    setNotice("");
    try {
      const result = await reconcileFirstFrameTask(target.record_id, reason);
      // 服务端按供应商真实回执裁决，两种结局对运营的含义完全不同，分开说清。
      setNotice(
        result.result === "RESUMED"
          ? `已对账：任务 ${result.task_id} 上游服务侧已受理，已回到生成队列继续处理。`
          : `已对账：任务 ${result.task_id} 上游服务侧未成功，已置为失败并走计费退回。`,
      );
      setPendingReconcile(null);
      await loadRecords();
    } catch (cause) {
      setReconcileError(
        cause instanceof Error && cause.message
          ? cause.message
          : "首帧任务对账失败：未知错误",
      );
    } finally {
      setReconcileBusy(false);
    }
  }

  async function submitRetry(reason: string) {
    if (!pendingRetry || retryBusy) return;
    const target = pendingRetry;
    const fingerprint = JSON.stringify({
      recordId: target.record_id,
      reason,
    });
    if (retryKeyRef.current?.fingerprint !== fingerprint) {
      retryKeyRef.current = { fingerprint, key: crypto.randomUUID() };
    }
    setRetryBusy(true);
    setRetryError("");
    setNotice("");
    try {
      const result = await retryGenerationRecord(
        target.record_id,
        reason,
        retryKeyRef.current.key,
      );
      retryKeyRef.current = null;
      // 两条重试路径的运营含义不同：重新入队（PENDING）会再次生成冻结积分，
      // 恢复存档（SUCCEEDED）沿用原有计费——分开说清，避免误读成重复扣费。
      setNotice(
        result.status === "PENDING"
          ? `已重新入队：任务 ${result.task_id} 将重新生成，并按规则再次生成冻结积分。`
          : `已恢复存档：任务 ${result.task_id} 将重试归档，沿用原有结果与计费。`,
      );
      setPendingRetry(null);
      await loadRecords();
    } catch (cause) {
      setRetryError(
        cause instanceof Error && cause.message
          ? cause.message
          : "重试生成任务失败：未知错误",
      );
    } finally {
      setRetryBusy(false);
    }
  }

  async function submitCompensation(reason: string) {
    if (!pendingCompensation || compensationBusy) return;
    const target = pendingCompensation;
    const credits = Number(compensationCredits.trim());
    if (!Number.isInteger(credits) || credits <= 0) {
      setCompensationError("补偿积分需为正整数");
      return;
    }
    const fingerprint = JSON.stringify({
      userId: target.user_id,
      recordId: target.record_id,
      credits,
    });
    if (compensationRetryRef.current?.fingerprint !== fingerprint) {
      compensationRetryRef.current = { fingerprint, key: crypto.randomUUID() };
    }
    setCompensationBusy(true);
    setCompensationError("");
    setNotice("");
    try {
      const result = await createCustomerAdjustment(
        target.user_id,
        {
          sourceDocumentType: "CREDIT_COMPENSATION",
          sourceDocumentRef: target.record_id,
          credits,
        },
        reason,
        compensationRetryRef.current.key,
      );
      setNotice(
        `已补偿 ${credits} 积分：客户余额现为 ${result.wallet_balance_after} 积分。`,
      );
      compensationRetryRef.current = null;
      setPendingCompensation(null);
      await loadRecords();
    } catch (cause) {
      setCompensationError(
        cause instanceof Error && cause.message
          ? cause.message
          : "积分补偿失败：未知错误",
      );
    } finally {
      setCompensationBusy(false);
    }
  }

  /** 记录详情主体：结论（分类、处理人、建议）在上，排查用的编号与凭证收在折叠区。 */
  const failedItems = items.filter((item) => FAILURE_STATUSES.has(item.status));
  const selectedRecords = items.filter((item) =>
    selectedKeys.has(recordKey(item)),
  );
  const drawerItem =
    drawerKey === null
      ? null
      : (items.find((item) => recordKey(item) === drawerKey) ?? null);

  function renderRecordDetail(item: AdminGenerationRecord) {
    return (
      <>
        {/* 方案 P1：详情分「概要 / 技术详情」——运营先看结论
                          （分类、谁来处理、积分是否退回），编号、凭证、状态码
                          这类排查字段收进折叠区。 */}
        <dl>
          {item.failure_category && item.failure_owner ? (
            <>
              <dt>原因分类</dt>
              <dd>
                {labelFrom(FAILURE_CATEGORY_LABELS, item.failure_category)}
              </dd>
              <dt>处理人</dt>
              <dd>{labelFrom(FAILURE_OWNER_LABELS, item.failure_owner)}</dd>
            </>
          ) : null}
          {item.failure_phase ? (
            <>
              <dt>失败阶段</dt>
              <dd>{labelFrom(FAILURE_PHASE_LABELS, item.failure_phase)}</dd>
            </>
          ) : null}
          {item.advice ? (
            <>
              <dt>修复建议</dt>
              <dd>{item.advice}</dd>
            </>
          ) : null}
          {FAILURE_STATUSES.has(item.status) ? (
            <>
              <dt>本轮积分退回</dt>
              <dd>
                {item.credits_refunded == null
                  ? "无法核验"
                  : item.credits_refunded
                    ? "已退回"
                    : "未退回"}
              </dd>
            </>
          ) : null}
        </dl>
        <details className="admin-generation-records__technical">
          {/* biome-ignore lint/a11y/noStaticElementInteractions: summary 是 details 的固有开关（原生可聚焦、可键盘切换），这里只借用它的点击做懒加载登记。 */}
          <summary
            onClick={(event) => {
              // 懒加载只在「即将打开」时触发：关闭动作不清空已加载内容。
              const container = event.currentTarget.closest("details");
              if (container instanceof HTMLDetailsElement && container.open) {
                return;
              }
              const key = recordKey(item);
              setOpenedDetails((prev) => {
                if (prev.has(key)) return prev;
                const next = new Set(prev);
                next.add(key);
                return next;
              });
            }}
          >
            技术详情
          </summary>
          <dl>
            <dt>服务 / 模型</dt>
            <dd>{formatProvider(item)}</dd>
            <dt>原始状态</dt>
            <dd>
              {labelFrom(GENERATION_STATUS_LABELS, item.status)}（{item.status}
              ）
            </dd>
            {!readOnly && item.error_message ? (
              <>
                <dt>错误说明</dt>
                <dd>{item.error_message}</dd>
              </>
            ) : null}
            <dt>记录编号</dt>
            <dd>
              <CopyDiagnosticReference
                value={item.record_id}
                label="任务编号"
              />
            </dd>
            {item.short_ref ? (
              <>
                <dt>错误编号</dt>
                <dd>
                  <CopyDiagnosticReference
                    value={item.short_ref}
                    label="错误编号"
                  />
                </dd>
              </>
            ) : null}
            {item.root_task_id ? (
              <>
                <dt>主记录</dt>
                <dd>
                  <CopyDiagnosticReference
                    value={item.root_task_id}
                    label="主记录编号"
                  />
                </dd>
              </>
            ) : null}
            <dt>结果引用</dt>
            <dd>{item.result_reference ?? "—"}</dd>
            <dt>上游服务任务凭证</dt>
            <dd>
              {item.provider_reference ? (
                <CopyDiagnosticReference
                  value={item.provider_reference}
                  label="上游服务任务凭证"
                />
              ) : (
                "—"
              )}
            </dd>
            <dt>错误码</dt>
            <dd>{item.error_code ?? "—"}</dd>
            {item.provider_error_code ? (
              <>
                <dt>上游服务错误码</dt>
                <dd>{item.provider_error_code}</dd>
              </>
            ) : null}
            {!readOnly && item.provider_message ? (
              <>
                <dt>上游服务原话</dt>
                <dd>{item.provider_message}</dd>
              </>
            ) : null}
            {item.status === "FAILED" && item.retryable != null ? (
              <>
                <dt>可否重试</dt>
                <dd>{item.retryable ? "可重试" : "不可重试"}</dd>
              </>
            ) : null}
            {item.upstream_status != null ? (
              <>
                <dt>上游状态码</dt>
                <dd>{item.upstream_status}</dd>
              </>
            ) : null}
            {!readOnly && item.upstream_reason ? (
              <>
                <dt>上游说明</dt>
                <dd>{item.upstream_reason}</dd>
              </>
            ) : null}
            <dt>记录数据</dt>
            <dd>
              {item.record_data_status === "CORRUPTED"
                ? "记录数据损坏"
                : "正常"}
            </dd>
          </dl>
          <RecordCallsPanel
            active={openedDetails.has(recordKey(item))}
            readOnly={readOnly}
            recordId={item.record_id}
            recordType={item.record_type}
          />
        </details>

        {item.status === "FAILED" ||
        item.status === "ARCHIVE_FAILED" ||
        item.status === "SUBMISSION_UNCERTAIN" ||
        item.status === "UNKNOWN" ? (
          <button
            className="admin-diagnostics__jump"
            type="button"
            onClick={() => switchView("diagnostics", item.record_id)}
          >
            查看诊断
          </button>
        ) : null}
        {!readOnly &&
        item.record_type === FIRST_FRAME_RECORD_TYPE &&
        item.status === SUBMISSION_UNCERTAIN ? (
          <button
            aria-label={`重新对账首帧任务 ${item.record_id}`}
            className="admin-generation-records__reconcile"
            type="button"
            onClick={() => {
              setPendingReconcile(item);
              setReconcileError("");
            }}
          >
            重新对账
          </button>
        ) : null}
        {item.handling_advice ? <p>{item.handling_advice}</p> : null}
        {!readOnly &&
        item.record_type === VIDEO_RECORD_TYPE &&
        item.retry_path ? (
          <button
            aria-label={`重试任务 ${item.record_id}`}
            type="button"
            onClick={() => {
              setPendingRetry(item);
              setRetryError("");
            }}
          >
            {item.retry_path === "ARCHIVE_ONLY"
              ? "恢复归档（不重新扣费）"
              : "重试任务"}
          </button>
        ) : null}
        {!readOnly &&
        item.retry_path === "ARCHIVE_ONLY" &&
        !FAILURE_STATUSES.has(item.status) ? (
          <button
            aria-label={`复制客户说明 ${item.record_id}`}
            type="button"
            onClick={() => void copyCustomerNote(item)}
          >
            复制客户说明
          </button>
        ) : null}
        {!readOnly && FAILURE_STATUSES.has(item.status) ? (
          <div className="admin-generation-records__actions">
            {canCompensate ? (
              <button
                aria-label={`补偿积分 ${item.record_id}`}
                type="button"
                onClick={() => {
                  setPendingCompensation(item);
                  setCompensationError("");
                  setCompensationCredits(
                    String(Math.max(0, item.charged_credits)),
                  );
                  compensationRetryRef.current = null;
                }}
              >
                补偿积分
              </button>
            ) : null}
            <button
              aria-label={`复制客户说明 ${item.record_id}`}
              type="button"
              onClick={() => void copyCustomerNote(item)}
            >
              复制客户说明
            </button>
          </div>
        ) : null}
      </>
    );
  }

  async function copyCustomerNote(item: AdminGenerationRecord) {
    setNotice("");
    try {
      await navigator.clipboard.writeText(customerNoteFor(item));
      setNotice(`已复制任务 ${item.record_id} 的客户说明，可直接转发。`);
    } catch {
      setNotice("复制失败：浏览器拒绝了剪贴板访问，请手动记录说明。");
    }
  }

  /** 释放当前预览的 object URL（若有）。 */
  function releasePreviewUrl() {
    if (!previewUrlRef.current) return;
    URL.revokeObjectURL(previewUrlRef.current);
    previewUrlRef.current = "";
  }

  /** 打开成片 / 生成图预览：先展示空壳，内容拉取成功后再点亮播放器。 */
  async function openPreview(item: AdminGenerationRecord) {
    const generation = ++previewGenerationRef.current;
    releasePreviewUrl();
    setPreview({ record: item, url: "", error: "" });
    try {
      const blob = await getGenerationRecordContent(
        item.record_type,
        item.record_id,
      );
      // 迟到的响应可能属于已关闭 / 已切换的预览：按代号丢弃，不点亮旧层。
      if (generation !== previewGenerationRef.current) return;
      const url = URL.createObjectURL(blob);
      previewUrlRef.current = url;
      setPreview({ record: item, url, error: "" });
    } catch (cause) {
      if (generation !== previewGenerationRef.current) return;
      setPreview({
        record: item,
        url: "",
        error:
          cause instanceof Error && cause.message
            ? cause.message
            : "读取生成内容失败：未知错误",
      });
    }
  }

  function closePreview() {
    // 作废在途请求：响应回来时不该再点亮已关闭的预览层。
    previewGenerationRef.current += 1;
    releasePreviewUrl();
    setPreview(null);
  }

  return (
    <section
      aria-label="生成记录"
      className="admin-panel admin-generation-records"
    >
      {onViewChange ? null : (
        <TabBar
          active={view}
          ariaLabel="生成记录页签"
          items={[
            { id: "records", label: "生成记录" },
            { id: "diagnostics", label: "失败诊断" },
          ]}
          onChange={(id) =>
            switchView(id === "diagnostics" ? "diagnostics" : "records")
          }
        />
      )}
      {view === "diagnostics" ? (
        <>
          {/* 方案 P1：页签默认先给近 7 天失败清单；交接了具体任务编号时让位。 */}
          <FailureDiagnostics
            initialTaskId={diagnosticTaskId}
            userId={initialUserId}
            readOnly={readOnly}
          />
        </>
      ) : (
        <>
          <div className="admin-actions">
            <button type="button" onClick={() => void loadRecords()}>
              {loading ? "刷新中…" : "刷新记录"}
            </button>
            {canExport ? (
              <button
                type="button"
                onClick={() =>
                  void downloadGenerationRecordsCsv({
                    userId: initialUserId || undefined,
                    username: filters.username || undefined,
                    projectName: filters.projectName || undefined,
                    status: filters.status || undefined,
                    recordType: filters.recordType || undefined,
                    failurePhase: filters.failurePhase || undefined,
                    taskRef: filters.taskRef || undefined,
                    createdFrom: filters.createdFrom || undefined,
                    createdTo: filters.createdTo || undefined,
                  }).catch((cause: unknown) =>
                    setError(
                      cause instanceof Error ? cause.message : "导出失败",
                    ),
                  )
                }
              >
                导出当前筛选 CSV
              </button>
            ) : null}
            <span>共 {total} 条</span>
          </div>

          <p className="admin-hint">
            记录视频、口播、图片和 AI
            评分调用。上游未返回精确成本时会明确标注，不以零成本代替。
          </p>
          <FilterBar
            ariaLabel="生成记录筛选"
            onReset={() => {
              setUsername(initialUsername);
              setProjectName("");
              setStatus(initialStatusGroup);
              setRecordType(initialRecordType);
              setFailurePhase("");
              setTaskRef(initialTaskRef);
              setCreatedFrom("");
              setCreatedTo("");
              setOffset(0);
              setFilters({
                username: initialUsername,
                projectName: "",
                status: initialStatusGroup,
                recordType: initialRecordType,
                failurePhase: "",
                taskRef: initialTaskRef,
                createdFrom: "",
                createdTo: "",
              });
            }}
            onSubmit={() => {
              setOffset(0);
              setFilters({
                username,
                projectName,
                status,
                recordType,
                // 类型切走时草稿可能残留阶段值，不能让它泄漏进查询。
                failurePhase:
                  recordType === ANALYSIS_RECORD_TYPE ? failurePhase : "",
                taskRef,
                createdFrom,
                createdTo,
              });
            }}
          >
            {compact ? null : (
              <label>
                公司名 / 账号
                <input
                  aria-label="生成账号"
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                />
              </label>
            )}
            <label>
              项目
              <input
                aria-label="生成项目"
                value={projectName}
                onChange={(event) => setProjectName(event.target.value)}
              />
            </label>
            <label>
              任务编号
              <input
                aria-label="生成任务编号"
                placeholder="任务编号、8 位错误编号或第三方任务号；重号用上游服务:凭证"
                value={taskRef}
                onChange={(event) => setTaskRef(event.target.value)}
              />
            </label>
            <label>
              类型
              <select
                aria-label="生成类型"
                value={recordType}
                onChange={(event) => {
                  const nextType = event.target.value;
                  setRecordType(nextType);
                  if (nextType !== ANALYSIS_RECORD_TYPE) {
                    setFailurePhase("");
                  }
                }}
              >
                <option value="">全部类型</option>
                {/* P2-1：类型下拉从词典生成——此前手写列表漏了口播分身/声音克隆，
                    且"首帧图片/人物表"与记录表里的类型列各说各话。 */}
                {Object.entries(GENERATION_RECORD_TYPE_LABELS).map(
                  ([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ),
                )}
              </select>
            </label>
            {recordType === ANALYSIS_RECORD_TYPE ? (
              <label>
                失败阶段
                <select
                  aria-label="失败阶段"
                  value={failurePhase}
                  onChange={(event) => setFailurePhase(event.target.value)}
                >
                  <option value="">全部阶段</option>
                  {Object.entries(FAILURE_PHASE_LABELS).map(
                    ([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ),
                  )}
                </select>
              </label>
            ) : null}
            <label>
              状态
              <select
                aria-label="生成状态"
                value={status}
                onChange={(event) => setStatus(event.target.value)}
              >
                <option value="">全部状态</option>
                {GENERATION_STATUS_FILTERS.map(({ value, label }) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              起始时间
              <input
                aria-label="生成起始时间"
                type="date"
                value={createdFrom}
                onChange={(event) => setCreatedFrom(event.target.value)}
              />
            </label>
            <label>
              截止时间
              <input
                aria-label="生成截止时间"
                type="date"
                value={createdTo}
                onChange={(event) => setCreatedTo(event.target.value)}
              />
            </label>
          </FilterBar>

          {!compact && !loading && summary === null ? (
            <PageBanner tone="notice">
              记录聚合暂不可用；列表数据不受影响。
            </PageBanner>
          ) : null}

          {!compact && summary && summary.total > 0 ? (
            <section className="admin-panel" aria-label="记录聚合">
              {/* 方案 P1：顶部聚合 4 张卡——先结论后明细。 */}
              <div className="economics-kpis economics-kpis--four">
                <article>
                  <span>成功率</span>
                  <strong>
                    {summary.success_rate_pct == null
                      ? "—"
                      : `${summary.success_rate_pct}%`}
                  </strong>
                  <small>
                    成功 {summary.succeeded_count ?? 0} / 共 {summary.total}
                  </small>
                </article>
                <article>
                  <span>平均耗时</span>
                  <strong>
                    {summary.avg_duration_seconds == null
                      ? "—"
                      : `${Math.round(summary.avg_duration_seconds)} 秒`}
                  </strong>
                  <small>仅统计成功任务</small>
                </article>
                <article>
                  <span>失败数</span>
                  <strong>{summary.failed_count ?? 0}</strong>
                  <small>含已取消与归档失败</small>
                </article>
                <article>
                  <span>失败原因 Top 3</span>
                  <strong>
                    {summary.failure_reasons.length === 0 ? "—" : ""}
                  </strong>
                  <small>
                    {businessFailureCounts(summary)
                      .slice(0, 3)
                      .map(([label, count]) => `${label} · ${count}`)
                      .join("；")}
                  </small>
                </article>
              </div>
              <p>
                {businessStatusCounts(summary)
                  .map(([label, count]) => `${label} ${count}`)
                  .join(" · ")}
              </p>
              {businessFailureCounts(summary).length > 0 ? (
                <ul>
                  {businessFailureCounts(summary).map(([label, count]) => (
                    <li key={label}>
                      {label} · {count} 次
                    </li>
                  ))}
                </ul>
              ) : null}
              {/* ADM-05：说明与"失败数"卡及失败诊断页的关系，避免两个页签的
                  数字被当成同一口径互相矛盾。 */}
              <p className="admin-hint">
                失败原因仅统计失败（FAILED）任务，与失败数卡同口径；“失败诊断”
                页含提交不确定、归档失败等需关注状态，数字可大于此处。
              </p>
            </section>
          ) : null}

          {error ? <PageBanner tone="error">{error}</PageBanner> : null}
          {notice ? <PageBanner tone="notice">{notice}</PageBanner> : null}

          {canCompensate && selectedRecords.length > 0 ? (
            <div
              className="admin-generation-records__batch"
              role="toolbar"
              aria-label="批量处理"
            >
              <strong>已选 {selectedRecords.length} 条失败记录</strong>
              <button type="button" onClick={() => setBatchOpen(true)}>
                批量补偿积分
              </button>
              <button type="button" onClick={() => setSelectedKeys(new Set())}>
                取消选择
              </button>
            </div>
          ) : null}

          {!loading && items.length === 0 ? (
            <PageBanner tone="notice">暂无生成记录。</PageBanner>
          ) : (
            <DataTable
              ariaLabel="用户生成记录列表"
              headers={
                <>
                  {!canCompensate ? null : (
                    <th>
                      <input
                        aria-label="选择本页全部失败记录"
                        type="checkbox"
                        checked={
                          failedItems.length > 0 &&
                          selectedKeys.size === failedItems.length
                        }
                        disabled={failedItems.length === 0}
                        onChange={(event) =>
                          setSelectedKeys(
                            event.target.checked
                              ? new Set(failedItems.map(recordKey))
                              : new Set(),
                          )
                        }
                      />
                    </th>
                  )}
                  <th>缩略图</th>
                  <th>时间</th>
                  {compact ? null : <th>客户</th>}
                  <th>项目</th>
                  <th>生成类型</th>
                  <th>状态</th>
                  <th>耗时</th>
                  <th>扣减积分</th>
                  {/* 成本与毛利对审计员可见（T18，决策 D1），与经营看板、成本核对同口径。 */}
                  <th>成本（¥）</th>
                  <th>毛利（¥）</th>
                  {/* 预览列随审计员整体隐藏：媒体端点对 auditor 一律 403。 */}
                  <th>操作</th>
                </>
              }
            >
              {items.map((item) => (
                <tr key={`${item.record_type}-${item.record_id}`}>
                  {!canCompensate ? null : (
                    <td>
                      {FAILURE_STATUSES.has(item.status) ? (
                        <input
                          aria-label={`选择记录 ${item.record_id}`}
                          type="checkbox"
                          checked={selectedKeys.has(recordKey(item))}
                          onChange={() =>
                            setSelectedKeys((previous) => {
                              const next = new Set(previous);
                              const key = recordKey(item);
                              if (next.has(key)) next.delete(key);
                              else next.add(key);
                              return next;
                            })
                          }
                        />
                      ) : null}
                    </td>
                  )}
                  <td>
                    <RecordThumbnail
                      active={!readOnly && item.has_preview}
                      compact
                      recordId={item.record_id}
                      recordType={item.record_type}
                    />
                  </td>
                  <td>{formatDateTime(item.created_at)}</td>
                  {compact ? null : (
                    <td>
                      <strong>{item.display_name || item.username}</strong>
                      <small>{item.username}</small>
                    </td>
                  )}
                  <td>{item.project_name ?? "—"}</td>
                  <td>
                    {labelFrom(GENERATION_RECORD_TYPE_LABELS, item.record_type)}
                  </td>
                  <td>
                    <StatusBadge
                      tone={
                        item.status === "SUCCEEDED"
                          ? "good"
                          : item.status === "FAILED"
                            ? "danger"
                            : "warn"
                      }
                    >
                      {generationStatusGroupLabel(item.status)}
                    </StatusBadge>
                  </td>
                  <td>{formatDuration(item.created_at, item.completed_at)}</td>
                  <td>
                    {item.charged_credits > 0
                      ? `${item.charged_credits} 积分`
                      : "0 积分"}
                  </td>
                  <td>{formatProviderCost(item)}</td>
                  <td>{formatTaskMargin(item)}</td>
                  <td>
                    {!readOnly ? (
                      <div className="admin-generation-records__preview-cell">
                        {item.has_preview ? (
                          <button
                            aria-label={`${previewActionLabel(item)} ${item.record_id}`}
                            className="admin-generation-records__preview"
                            type="button"
                            onClick={() => void openPreview(item)}
                          >
                            {previewActionLabel(item)}
                          </button>
                        ) : (
                          <span className="admin-generation-records__preview-empty">
                            无产物
                          </span>
                        )}
                      </div>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setDrawerKey(recordKey(item))}
                    >
                      查看详情
                    </button>
                  </td>
                </tr>
              ))}
            </DataTable>
          )}

          <Pagination
            disabled={loading}
            limit={PAGE_SIZE}
            offset={offset}
            total={total}
            onPageChange={setOffset}
          />

          {/* 详情抽屉（T33）：从右侧滑出，结论在上、技术字段折叠；表格行高不再随展开变化。 */}
          {drawerItem ? (
            <aside aria-label="记录详情" className="admin-record-drawer">
              <header>
                <h3>
                  {labelFrom(
                    GENERATION_RECORD_TYPE_LABELS,
                    drawerItem.record_type,
                  )}
                  {" · "}
                  {drawerItem.project_name ?? drawerItem.record_id}
                </h3>
                <button type="button" onClick={() => setDrawerKey(null)}>
                  关闭
                </button>
              </header>
              {renderRecordDetail(drawerItem)}
            </aside>
          ) : null}
        </>
      )}

      <BatchCompensateDialog
        open={batchOpen && canCompensate}
        records={selectedRecords}
        onClose={() => setBatchOpen(false)}
        onFinished={() => {
          setSelectedKeys(new Set());
          void loadRecords();
        }}
      />

      {/* 首帧对账：standard 级。该端点不接受也不消费 reason（服务端按供应商
          真实回执自行裁决并写审计），让运营手填一个被丢弃的原因只会制造
          "已经留痕"的错觉，因此这里不放原因输入，只把后果说明白。 */}
      <ConfirmDialog
        busy={reconcileBusy}
        confirmLabel="重新对账"
        description={
          pendingReconcile
            ? `将向图像上游服务核对任务 ${pendingReconcile.record_id} 的真实提交结果：已受理则回到生成队列继续处理；未成功则置为失败并退回生成冻结积分。同一任务重复对账会被拒绝。`
            : undefined
        }
        error={reconcileError}
        level="standard"
        open={pendingReconcile !== null && !readOnly}
        title="重新对账首帧任务"
        onClose={() => {
          if (reconcileBusy) return;
          setPendingReconcile(null);
          setReconcileError("");
        }}
        onConfirm={(reason) => void submitReconcile(reason)}
      />

      <ConfirmDialog
        busy={retryBusy}
        confirmLabel="重新入队"
        description={
          pendingRetry
            ? pendingRetry.retry_path === "ARCHIVE_ONLY"
              ? `恢复任务 ${pendingRetry.record_id} 的已有成片归档，不重新生成或扣费；服务端再次核对条件。`
              : `将按原规则重新入队任务 ${pendingRetry.record_id} 并预扣积分；服务端再次核对未触达上游服务条件，不满足时拒绝。`
            : undefined
        }
        error={retryError}
        level="reason"
        open={pendingRetry !== null && !readOnly}
        title="重试生成任务"
        onClose={() => {
          if (retryBusy) return;
          setPendingRetry(null);
          setRetryError("");
        }}
        onConfirm={(reason) => void submitRetry(reason)}
      />

      {/* 补偿积分走既有调账通道（CREDIT_COMPENSATION）：数量默认填该条被扣的
          积分、可改；确认后直接进客户钱包，因此是 reasonAndAck 级。 */}
      <ConfirmDialog
        busy={compensationBusy}
        confirmLabel="发放补偿"
        description={
          pendingCompensation
            ? `将向客户 ${pendingCompensation.username} 发放一笔积分补偿（来源单据：记录 ${pendingCompensation.record_id}）。`
            : undefined
        }
        error={compensationError}
        level="reasonAndAck"
        open={pendingCompensation !== null && canCompensate}
        title="补偿积分"
        onClose={() => {
          if (compensationBusy) return;
          setPendingCompensation(null);
          setCompensationError("");
        }}
        onConfirm={(reason) => void submitCompensation(reason)}
      >
        <label>
          补偿积分
          <input
            aria-label="补偿积分数量"
            inputMode="numeric"
            value={compensationCredits}
            onChange={(event) => setCompensationCredits(event.target.value)}
          />
        </label>
      </ConfirmDialog>

      {/* 成片 / 生成图预览（P2-2）：content 端点为高敏读取（服务端写审计），
          只在显式点击时拉取；遮罩点击或 Esc 关闭并释放 object URL。 */}
      {preview ? (
        // biome-ignore lint/a11y/noStaticElementInteractions: 遮罩是 aria-modal dialog 模式的标准视觉层，键盘经 Esc 与对话框内控件交互
        <div
          className="admin-dialog-overlay"
          onClick={closePreview}
          onKeyDown={(event) => {
            if (event.key === "Escape") closePreview();
          }}
          role="presentation"
        >
          <section
            aria-label={previewTitle(preview.record)}
            aria-modal="true"
            className="admin-dialog admin-generation-records__preview-dialog"
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => event.stopPropagation()}
            role="dialog"
          >
            <h2>{previewTitle(preview.record)}</h2>
            <p className="admin-hint admin-dialog__description">
              {`任务 ${preview.record.record_id} · ${preview.record.username} · ${labelFrom(
                GENERATION_RECORD_TYPE_LABELS,
                preview.record.record_type,
              )}`}
            </p>
            {preview.error ? (
              <PageBanner tone="error">{preview.error}</PageBanner>
            ) : preview.url ? (
              VIDEO_PREVIEW_TYPES.has(preview.record.record_type) ? (
                <video
                  aria-label={`成片 ${preview.record.record_id}`}
                  className="admin-generation-records__preview-media"
                  controls
                  muted
                  src={preview.url}
                />
              ) : (
                <img
                  alt={`生成图 ${preview.record.record_id}`}
                  className="admin-generation-records__preview-media"
                  src={preview.url}
                />
              )
            ) : (
              <p className="admin-hint">正在读取生成结果…</p>
            )}
            <div className="admin-actions">
              <button type="button" onClick={closePreview}>
                关闭
              </button>
            </div>
          </section>
        </div>
      ) : null}
    </section>
  );
}

function formatProvider(item: AdminGenerationRecord): string {
  return [item.provider, item.model].filter(Boolean).join(" / ") || "本地处理";
}

/** ADM-14 任务级毛利：扣减积分（1 元 = 10 积分）− 已确认成本（元）。
 *  成本待核对/估算时毛利同样待核对——不把未知当零算出虚高毛利。 */
function formatTaskMargin(item: AdminGenerationRecord): string {
  if (item.provider_cost_status === "NOT_APPLICABLE") {
    return item.charged_credits > 0
      ? formatFen(Math.round((item.charged_credits / 10) * 100))
      : "无收费";
  }
  if (item.provider_cost_status !== "KNOWN" || item.provider_cost === null) {
    return "待核对";
  }
  const marginFen =
    Math.round((item.charged_credits / 10) * 100) -
    Math.round(item.provider_cost * 100);
  return `${marginFen < 0 ? "-" : ""}${formatFen(Math.abs(marginFen))}`;
}

function formatProviderCost(item: AdminGenerationRecord): string {
  if (item.provider_cost_status === "NOT_APPLICABLE") {
    return "无付费调用";
  }
  if (
    item.provider_cost_status === "UNAVAILABLE" ||
    item.provider_cost === null
  ) {
    return "成本待核对";
  }
  // provider_cost 是元（float），先换算成分为整数再走 formatFen，
  // 避免 1.25 * 100 = 125.00000000000001 这类浮点尾数。
  const fen = Math.round(item.provider_cost * 100);
  if (item.provider_cost_status === "ESTIMATED") {
    return `估算 ${formatFen(fen)}`;
  }
  return formatFen(fen);
}

/** 失败记录的客户说明文案（方案 P1-4「复制给客户的说明」）。
 *
 *  面向客户/客服的口吻：只说发生了什么、怎么处理、积分怎么算，不出现内部
 *  错误码与处理人角色——那些是运营自己看的。 */
function customerNoteFor(item: AdminGenerationRecord): string {
  const lines = [
    "【生成任务处理说明】",
    `任务编号：${item.short_ref ?? item.record_id}`,
    `业务类型：${labelFrom(GENERATION_RECORD_TYPE_LABELS, item.record_type)}`,
  ];
  lines.push(
    item.retry_path === "ARCHIVE_ONLY"
      ? "任务情况：成片已生成，保存尚未完成，我们正在核对保存状态。"
      : "任务情况：本次任务未完成，我们正在核对任务和结果。后续以确认结果为准。",
  );
  lines.push(
    item.credits_refunded === true
      ? "积分处理：已确认本轮任务积分退回，请核对账户记录。"
      : item.credits_refunded === false
        ? "积分处理：本轮积分尚未退回，需核对账户记录；后续处理以核对结果为准。"
        : "积分处理：请与客服核对本次消耗的积分。",
  );
  return lines.join("\n");
}

function formatDuration(createdAt: string, completedAt: string | null): string {
  if (!completedAt) return "进行中";
  const seconds = Math.max(
    0,
    Math.round(
      (parseUtcTimestamp(completedAt) - parseUtcTimestamp(createdAt)) / 1000,
    ),
  );
  if (!Number.isFinite(seconds)) return "—";
  const minutes = Math.floor(seconds / 60);
  return minutes > 0 ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
}

function recordKey(item: AdminGenerationRecord): string {
  return `${item.record_type}-${item.record_id}`;
}

/** 预览动作文案：视频类看的是成片，图片类看的是生成图。 */
function previewActionLabel(item: AdminGenerationRecord): string {
  return VIDEO_PREVIEW_TYPES.has(item.record_type) ? "查看成片" : "查看图片";
}

function previewTitle(item: AdminGenerationRecord): string {
  return VIDEO_PREVIEW_TYPES.has(item.record_type) ? "成片预览" : "生成图预览";
}

function businessStatusCounts(
  summary: AdminGenerationRecordSummaryCards,
): Array<[string, number]> {
  const counts = new Map<string, number>();
  for (const row of summary.counts) {
    const label = generationStatusGroupLabel(row.status);
    counts.set(label, (counts.get(label) ?? 0) + row.count);
  }
  return [...counts];
}

function businessFailureCounts(
  summary: AdminGenerationRecordSummaryCards,
): Array<[string, number]> {
  const counts = new Map<string, number>();
  for (const reason of summary.failure_reasons) {
    const label =
      FAILURE_CATEGORY_LABELS[reason.failure_category ?? "UNCLASSIFIED"] ??
      "未归类";
    counts.set(label, (counts.get(label) ?? 0) + reason.count);
  }
  return [...counts].sort((a, b) => b[1] - a[1]);
}
