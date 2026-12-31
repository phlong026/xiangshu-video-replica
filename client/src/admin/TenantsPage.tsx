import { useEffect, useRef, useState } from "react";
import { adminRead, adminWrite, createIdempotencyKey } from "../api.admin";
import { ConfirmDialog } from "./ui/ConfirmDialog";
import { PageBanner } from "./ui/PageBanner";
import "./tenants.css";

const path = "/api/control/platform/tenants";
const states = { ACTIVE: "服务中", SUSPENDED: "已暂停", EXPIRED: "已到期" };
const actions = {
  open: "开通公司",
  admin: "更换管理员",
  renew: "确认续期",
  recharge: "登记到账",
  status: "变更状态",
};
type Tenant = {
  id: string;
  name: string;
  slug: string;
  status: keyof typeof states;
  valid_until: string;
  admin_username: string;
  renewal_requested_at: string | null;
  member_count: number;
  balance_credits: number;
  reserved_credits: number;
  charged_credits: number;
  paid_fen: number;
  refunded_credits: number;
  pending_payment_count: number;
  pending_refund_count: number;
  pending_count: number;
  reconciliation_count: number;
  known_cost_fen: number;
  unresolved_cost_count: number;
  shared_cost_count: number;
};
type Action =
  | { type: "open" }
  | { type: Exclude<keyof typeof actions, "open">; row: Tenant };
const money = (fen: number) =>
  (fen / 100).toLocaleString("zh-CN", { style: "currency", currency: "CNY" });
const date = (iso: string) =>
  new Date(iso).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
const message = (cause: unknown) =>
  cause instanceof Error ? cause.message : "请求失败，请重试";

function EditCompany({
  action,
  onClose,
  onSaved,
}: {
  action: Action;
  onClose: () => void;
  onSaved: (text: string) => void;
}) {
  const { type } = action;
  const row = action.type === "open" ? null : action.row;
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const fields = useRef<HTMLDivElement>(null);
  const retry = useRef<{ key: string; reason: string } | null>(null);
  const suspend = row?.status !== "SUSPENDED";
  const title =
    type === "status" ? (suspend ? "暂停公司" : "恢复公司") : actions[type];
  async function submit(reason: string) {
    if (busy || !fields.current) return;
    const data: Record<string, string | number> = {};
    for (const input of fields.current.querySelectorAll("input")) {
      if (!input.reportValidity()) return;
      data[input.name] =
        input.type === "password" ? input.value : input.value.trim();
    }
    if (type === "status") data.status = suspend ? "SUSPENDED" : "ACTIVE";
    if (data.valid_until) {
      const end = new Date(`${String(data.valid_until)}T23:59:59+08:00`);
      if (
        end.getTime() <=
        Math.max(Date.now(), row ? Date.parse(row.valid_until) : 0)
      ) {
        setError("到期日必须晚于当前时间和原到期日。");
        return;
      }
      data.valid_until = end.toISOString();
    }
    if (type === "recharge") {
      const [yuan, fraction = ""] = String(data.amount_fen).split(".");
      data.amount_fen = Number(yuan) * 100 + Number(fraction.padEnd(2, "0"));
      if (data.amount_fen < 1 || data.amount_fen > 2147483647) {
        setError("请核对实际到账金额。");
        return;
      }
    }
    setBusy(true);
    setError("");
    if (retry.current?.reason !== reason)
      retry.current = { key: createIdempotencyKey(), reason };
    try {
      const receipt = await adminWrite<{ order_no?: string; credits?: number }>(
        row ? `${path}/${encodeURIComponent(row.id)}/${type}` : path,
        data,
        reason,
        `${title}失败`,
        retry.current.key,
      );
      onSaved(
        receipt.order_no
          ? `已入账 ${receipt.credits} 积分，单号 ${receipt.order_no}`
          : `${title}成功`,
      );
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <ConfirmDialog
      open
      title={title}
      description={
        <>
          {row && (
            <strong>
              {row.name} · {row.slug}{" "}
            </strong>
          )}
          {type === "admin"
            ? "交接后原管理员将退出，未提交的排期需重新确认。"
            : type === "status"
              ? suspend
                ? "将撤销登录和密钥，并停止未提交的排期。"
                : "旧凭证和排期不会自动恢复。"
              : type === "recharge"
                ? "仅登记已核实的线下实收款，不延长服务期。"
                : "服务期与积分分别核算。到期日按北京时间计算。"}
        </>
      }
      level="reasonAndAck"
      busy={busy}
      error={error}
      onConfirm={(reason) => void submit(reason)}
      onClose={onClose}
    >
      <div
        className="tenant-fields"
        ref={fields}
        onChange={() => {
          retry.current = null;
        }}
      >
        {type === "open" && (
          <>
            <label>
              公司名称
              <input name="name" required maxLength={48} />
            </label>
            <label>
              登录短码
              <input
                name="slug"
                required
                minLength={2}
                maxLength={40}
                pattern="[a-z0-9][a-z0-9\-]{1,39}"
                placeholder="小写字母、数字或短横线"
              />
            </label>
          </>
        )}
        {(type === "open" || type === "admin") && (
          <>
            <label>
              新管理员账号
              <input
                name="username"
                required
                minLength={3}
                maxLength={32}
                autoComplete="off"
              />
            </label>
            <label>
              初始密码
              <input
                type="password"
                name="password"
                required
                minLength={8}
                maxLength={128}
                autoComplete="new-password"
              />
            </label>
          </>
        )}
        {(type === "open" || type === "renew") && (
          <label>
            到期日
            <input name="valid_until" type="date" required />
          </label>
        )}
        {type === "recharge" && (
          <label>
            实收金额（元）
            <input
              name="amount_fen"
              required
              inputMode="decimal"
              pattern="[0-9]+(\.[0-9]{1,2})?"
            />
          </label>
        )}
        {(type === "open" || type === "renew" || type === "recharge") && (
          <label>
            唯一核单凭据
            <input name="reference" required maxLength={80} />
          </label>
        )}
      </div>
    </ConfirmDialog>
  );
}

export function TenantsPage() {
  const [rows, setRows] = useState<Tenant[] | null>(null);
  const [search, setSearch] = useState("");
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const [unassigned, setUnassigned] = useState("");
  const [notice, setNotice] = useState("");
  const [editing, setEditing] = useState<Action | null>(null);
  useEffect(() => {
    void revision;
    let active = true;
    setError("");
    setRows(null);
    void adminRead<{
      tenants: Tenant[];
      unassigned_count: number;
      unassigned_credits: number;
    }>(path, "公司列表读取失败")
      .then((result) => {
        if (!active) return;
        setRows(result.tenants);
        setUnassigned(
          result.unassigned_count
            ? `旧单待核 ${result.unassigned_count} 笔，冻结 ${result.unassigned_credits} 积分。请核对原预占和资金批次。`
            : "",
        );
      })
      .catch((e) => {
        if (active) setError(message(e));
      });
    return () => {
      active = false;
    };
  }, [revision]);
  const visible = rows?.filter((r) =>
    [r.name, r.slug, r.admin_username].some((s) =>
      s.toLowerCase().includes(search.trim().toLowerCase()),
    ),
  );
  return (
    <section className="tenant-page" aria-label="公司授权与核单">
      <div className="tenant-tools">
        <input
          type="search"
          placeholder="公司、短码或管理员"
          aria-label="搜索公司"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <button type="button" onClick={() => setRevision((x) => x + 1)}>
          刷新
        </button>
        <button type="button" onClick={() => setEditing({ type: "open" })}>
          开通公司
        </button>
      </div>
      {rows && unassigned && (
        <PageBanner tone="warning">{unassigned}</PageBanner>
      )}
      {error && <PageBanner tone="error">{error}</PageBanner>}
      {notice && <PageBanner tone="notice">{notice}</PageBanner>}
      {!rows && !error && <p role="status">正在读取公司…</p>}
      {rows && (
        <p className="admin-hint">
          {rows.length} 家公司 ·{" "}
          {rows.filter((r) => r.renewal_requested_at).length} 家待续期 ·{" "}
          {rows.filter((r) => r.reconciliation_count).length} 家账务待核
        </p>
      )}
      {visible?.length === 0 && (
        <p>
          {rows?.length
            ? "没有匹配的公司，请调整搜索条件。"
            : "还没有公司，请先开通公司并指定管理员。"}
        </p>
      )}
      {visible?.map((row) => (
        <article className="tenant-line" key={row.id}>
          <header>
            <strong>{row.name}</strong>
            <span>
              {states[row.status]}{" "}
              {row.renewal_requested_at ? " · 已申请续期" : ""}
            </span>
          </header>
          <p>
            短码 {row.slug} · 管理员 {row.admin_username} · 在用{" "}
            {row.member_count} 人 · 到期 {date(row.valid_until)}
          </p>
          <div className="tenant-figures">
            <span>累计实收 {money(row.paid_fen)}</span>
            <span>可用 {row.balance_credits} 分</span>
            <span>在途 {row.reserved_credits} 分</span>
            <span>累计消耗 {row.charged_credits} 分</span>
            <span>退款扣回 {row.refunded_credits} 积分</span>
            <span>已知成本 {money(row.known_cost_fen)}</span>
          </div>
          <p className="admin-hint">
            待付款 {row.pending_payment_count} · 待结算 {row.pending_count} ·
            待退付 {row.pending_refund_count} · 成本待核{" "}
            {row.unresolved_cost_count} · 共享采购 {row.shared_cost_count} ·
            对账异常 {row.reconciliation_count}
          </p>
          <div className="tenant-tools">
            {(["renew", "recharge", "admin", "status"] as const).map((type) => (
              <button
                type="button"
                key={type}
                onClick={() => setEditing({ type, row })}
              >
                {type === "status"
                  ? row.status === "SUSPENDED"
                    ? "恢复公司"
                    : "暂停公司"
                  : actions[type]}
              </button>
            ))}
          </div>
        </article>
      ))}
      {editing && (
        <EditCompany
          action={editing}
          onClose={() => setEditing(null)}
          onSaved={(text) => {
            setNotice(text);
            setEditing(null);
            setRevision((x) => x + 1);
          }}
        />
      )}
    </section>
  );
}
