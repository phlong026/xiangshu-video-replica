// T32 — admin activation frontend adapter.
//
// The customer V3 control plane lives behind the T09 admin session
// (HttpOnly `admin_session` cookie on /api/control) plus the per-session CSRF
// token returned by the login/session response. The CSRF token is held in a
// module-level variable only: it never reaches localStorage, sessionStorage,
// or any other browser persistence. The server can deterministically restore
// it from the HttpOnly session cookie after a page refresh.
//
// Every write goes out with the dev-doc §15 admin write contract:
// `confirm: true`, a non-blank `reason`, and a unique `Idempotency-Key`
// header, alongside the `X-Admin-CSRF` header; responses carry the audit
// `request_id` that the pages surface to the operator.

import {
  type CustomerCreditConfig,
  type CustomerPricing,
  type CustomerRechargePackage,
  clearAdminCsrfToken,
  getAdminCsrfToken,
  notifyAdminSessionExpired,
  resolveManagedMediaUrl,
  setAdminCsrfToken,
} from "./api";
import { apiBaseUrl } from "./apiBase";
import { createControlRequest } from "./controlRequest";

export async function getCustomerPricing(): Promise<CustomerPricing> {
  const response = await requestControl(
    "/api/control/settings/customer-pricing",
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取积分价格失败");
  return (await response.json()) as CustomerPricing;
}

export function updateCustomerPricing(
  config: CustomerCreditConfig,
  expectedVersion: number,
  reason: string,
  idempotencyKey: string,
): Promise<CustomerPricing> {
  return adminWrite<CustomerPricing>(
    "/api/control/settings/customer-pricing",
    { config, expected_version: expectedVersion },
    reason,
    "保存积分价格失败",
    idempotencyKey,
    "PUT",
  );
}

/** 充值套餐的写入草稿（管理端新建/更新共用；客户侧类型同名复用）。 */
export type RechargePackageDraft = {
  name: string;
  amount_fen: number;
  credits: number;
  /** 折扣率 4 位小数字符串（如 "0.9000"）；null = 无折扣档位。 */
  discount_rate: string | null;
  discount_interfaces: string[];
  sort_order: number;
  available_from?: string | null;
  available_to?: string | null;
  is_active: boolean;
};

/** 管理端套餐列表（含停用行；GET /api/control/settings/recharge-packages）。 */
export async function listRechargePackages(): Promise<
  CustomerRechargePackage[]
> {
  const body = await adminRead<{ items: CustomerRechargePackage[] }>(
    "/api/control/settings/recharge-packages",
    "读取充值套餐失败",
  );
  return body.items;
}

/** 新建套餐（POST；写契约 + 幂等快照 + 审计）。 */
export function createRechargePackage(
  draft: RechargePackageDraft,
  reason: string,
  idempotencyKey?: string,
): Promise<CustomerRechargePackage> {
  return adminWrite<CustomerRechargePackage>(
    "/api/control/settings/recharge-packages",
    { ...draft },
    reason,
    "新建充值套餐失败",
    idempotencyKey,
    "POST",
  );
}

/** 更新套餐（PUT；乐观锁 expected_version 不符 → 409）。 */
export function updateRechargePackage(
  packageId: string,
  draft: RechargePackageDraft,
  expectedVersion: number,
  reason: string,
  idempotencyKey?: string,
): Promise<CustomerRechargePackage> {
  return adminWrite<CustomerRechargePackage>(
    `/api/control/settings/recharge-packages/${encodeURIComponent(packageId)}`,
    { ...draft, expected_version: expectedVersion },
    reason,
    "更新充值套餐失败",
    idempotencyKey,
    "PUT",
  );
}

import type {
  BillingSettings,
  ControlSettings,
  CustomerApiKey,
  ProviderName,
  ProviderTestResult,
} from "./api";
import type { components } from "./generated/api";

export type CustomerPaymentSettings = Pick<ControlSettings, "billing" | "zpay">;
export async function getCustomerPaymentSettings(): Promise<CustomerPaymentSettings> {
  const response = await requestControl(
    "/api/control/settings/customer-payments",
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取支付配置失败");
  return response.json();
}
export type WechatSelfCheckResult = {
  ok: boolean;
  code: string | null;
  message: string;
  verification_mode?: "public_key" | "platform_certificate";
  platform_certificates?: number;
};
/**
 * 真实调一次微信 /v3/certificates 验证已保存的商户三件套（只读探测）.
 *
 * 服务端确实只读：不落库、不动平台证书缓存（`account_admin_routes.py:336-341`）。
 * 但它是控制面的 **POST**，而该车道的 POST 强制 CSRF——缺 `X-Admin-CSRF` 会被
 * `admin_auth_routes.py` 以 403 `ADMIN_CSRF_REQUIRED` 拒掉。所以这里必须走
 * `adminWrite`（它会带该头）；该路由不消费请求体，`confirm`/`reason`/
 * `Idempotency-Key` 随之发出但不被读取。
 *
 * 原先这里是裸 `requestControl` + `{ method: "POST" }`，**不带任何 CSRF 头**，
 * 生产环境必然 403——只因为 `PaymentSettingsSection.test.tsx` 把本模块整个 mock
 * 掉了，才一直没被测试拦住。
 */
export async function selfCheckWechatNative(): Promise<WechatSelfCheckResult> {
  return adminWrite<WechatSelfCheckResult>(
    "/api/control/settings/customer-payments/wechat-native/self-check",
    {},
    "微信商户凭据自检",
    "凭据自检失败",
  );
}
export function updateCustomerPaymentBilling(
  input: Omit<BillingSettings, "charged_unit_price_fen">,
  reason: string,
  key?: string,
): Promise<BillingSettings> {
  return adminWrite(
    "/api/control/settings/customer-payments/billing",
    input,
    reason,
    "保存支付配置失败",
    key,
    "PATCH",
  );
}
export function updateCustomerPaymentZPay(
  input: {
    pid: string;
    key?: string;
    enabled_channels: Array<"alipay" | "wxpay">;
    /** F4：换绑影响面显式确认（pid 变更/渠道收窄 + 在途单>0 时后端要求）。 */
    rotation_acknowledged?: boolean;
  },
  reason: string,
  key?: string,
): Promise<ControlSettings["zpay"]> {
  return adminWrite(
    "/api/control/settings/customer-payments/zpay",
    input,
    reason,
    "保存支付配置失败",
    key,
    "PATCH",
  );
}
export type AccountCreditSummary = {
  user_id: string;
  available_credits: number;
  reserved_credits: number;
  total_consumed_credits: number;
  software_consumed_credits: number;
  other_consumed_credits: number;
  tokens: CustomerApiKey[];
};
export function reconcileAccountRecharge(
  userId: string,
  orderNo: string,
  reason: string,
  key: string,
): Promise<unknown> {
  return adminWrite(
    `/api/control/customers/${encodeURIComponent(userId)}/recharge-orders/${encodeURIComponent(orderNo)}/reconcile`,
    {},
    reason,
    "充值订单核验失败",
    key,
  );
}
export async function getAccountCreditSummary(
  userId: string,
): Promise<AccountCreditSummary> {
  const response = await requestControl(
    `/api/control/customers/${encodeURIComponent(userId)}/account-summary`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取账号查账失败");
  return response.json();
}

const DEFAULT_TIMEOUT_MS = 5_000;
const CSRF_HEADER = "X-Admin-CSRF";
const IDEMPOTENCY_KEY_HEADER = "Idempotency-Key";

// A8（2026-09-02 评估）：管理端错误类统一为一个实现。历史上五个域各复制
// 了同一个类（AdminCustomerError / AdminDeviceError / AdminAdjustmentError /
// AdminSessionError / AdminAuditError），语义完全相同；现在它们都是
// AdminControlError 的别名，`instanceof` 在所有调用点继续成立。
export class AdminControlError extends Error {
  readonly status: number | undefined;
  readonly code: string | undefined;

  constructor(message: string, status?: number, code?: string) {
    super(message);
    this.name = "AdminControlError";
    this.status = status;
    this.code = code;
  }
}

export class AdminActivationError extends AdminControlError {
  constructor(message: string, status?: number, code?: string) {
    super(message, status, code);
    this.name = "AdminActivationError";
  }
}

/** Drop the in-memory session state (logout, expiry, tests). */
export function clearAdminActivationSession(): void {
  clearAdminCsrfToken();
  // 未确认的付费探针属于上一个登录身份，不得带进下一个会话。
  unresolvedPaidProbes.clear();
}

function requireCsrfToken(): string {
  const token = getAdminCsrfToken();
  if (!token) {
    throw new AdminActivationError(
      "管理登录令牌缺失，请重新登录后再执行写操作",
      401,
      "ADMIN_CSRF_UNAVAILABLE",
    );
  }
  return token;
}

function newIdempotencyKey(): string {
  const cryptoRef = globalThis.crypto;
  if (cryptoRef && typeof cryptoRef.randomUUID === "function") {
    return cryptoRef.randomUUID();
  }
  return `idem-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 14)}`;
}

/**
 * Mint an idempotency key for one logical submission.
 *
 * The server (T12) keeps a replay snapshot keyed by (actor, route, key digest)
 * so that a retry after an ambiguous failure (timeout / network error) replays
 * the original response instead of creating a second batch. Pages therefore
 * mint a key on the first submit attempt and reuse it for retries of that
 * same submission; a fresh key is minted only after the previous submission
 * reached a definitive outcome.
 */
export function createIdempotencyKey(): string {
  return newIdempotencyKey();
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function parseActivationError(
  response: Response,
  fallback: string,
): Promise<AdminActivationError> {
  let code: string | undefined;
  let message: string | undefined;
  try {
    const payload: unknown = await response.json();
    if (isRecord(payload) && isRecord(payload.detail)) {
      code =
        typeof payload.detail.code === "string"
          ? payload.detail.code
          : undefined;
      message =
        typeof payload.detail.message === "string"
          ? payload.detail.message
          : undefined;
    } else if (isRecord(payload) && typeof payload.detail === "string") {
      message = payload.detail;
    }
  } catch {
    // A non-JSON body must not hide the HTTP status.
  }
  const text = message?.trim()
    ? `${fallback}：${message}（${response.status}）`
    : `${fallback}（${response.status}）`;
  return new AdminActivationError(text, response.status, code);
}

// 控制面请求骨架统一走 controlRequest 工厂（与 api.ts 共享）；本侧策略：
// 5 秒默认超时；401 通知豁免登录/换登/会话读三条路径（认证失败由登录
// 表单自己处理，受保护读写才关闭管理界面）；写路径的 CSRF 一律由
// adminWrite 显式携带，不做隐式自动补；超时抛 AdminActivationError。
// 会话函数用惰性引用：页面测试会对 ../api 做整体 mock（只给业务函数），
// 配置在模块初始化期就读绑定会把这类既有 mock 全部炸掉。
const requestControl = createControlRequest({
  defaultTimeoutMs: DEFAULT_TIMEOUT_MS,
  baseUrl: apiBaseUrl,
  csrfSnapshot: () => getAdminCsrfToken(),
  onUnauthorized: (csrfAtStart) => notifyAdminSessionExpired(csrfAtStart),
  unauthorizedExempt: (path, init) =>
    path === "/api/control/admin/session/password" ||
    path === "/api/control/admin/session/exchange" ||
    (path === "/api/control/admin/session" && init.method === "GET"),
  autoCsrfForWrites: false,
  timeoutError: (message) => new AdminActivationError(message),
});

export async function adminWrite<T>(
  path: string,
  fields: Record<string, unknown>,
  reason: string,
  fallback: string,
  idempotencyKey?: string,
  method: "POST" | "PATCH" | "PUT" | "DELETE" = "POST",
  timeoutMs: number = DEFAULT_TIMEOUT_MS,
): Promise<T> {
  const csrf = requireCsrfToken();
  const response = await requestControl(
    path,
    {
      method,
      headers: {
        [CSRF_HEADER]: csrf,
        [IDEMPOTENCY_KEY_HEADER]: idempotencyKey ?? newIdempotencyKey(),
      },
      body: JSON.stringify({ ...fields, confirm: true, reason }),
    },
    timeoutMs,
  );
  if (!response.ok) {
    throw await parseActivationError(response, fallback);
  }
  return (await response.json()) as T;
}

export async function adminRead<T>(path: string, fallback: string): Promise<T> {
  const response = await requestControl(path, { method: "GET" });
  if (!response.ok) {
    throw await parseActivationError(response, fallback);
  }
  return response.json() as Promise<T>;
}

export interface AdminRechargeOrder {
  id: string;
  user_id: string;
  username: string;
  display_name?: string;
  order_no: string;
  status: "PENDING" | "PAID" | "FAILED" | "CLOSED";
  amount_fen: number;
  credits: number;
  channel: string;
  provider: string;
  /** ZPay settles here; a WeChat Native order keeps it null by constraint. */
  provider_trade_no: string | null;
  /** WeChat Native's trade reference; null for every other provider. */
  transaction_id: string | null;
  created_at: string;
  paid_at: string | null;
}

export type AdminWalletTransaction =
  components["schemas"]["ControlWalletTransaction"];

interface AdminListPage<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export async function listAdminRechargeOrders(
  options: {
    status?: string;
    orderNo?: string;
    userId?: string;
    username?: string;
    channel?: string;
    createdFrom?: string;
    createdTo?: string;
    limit?: number;
    offset?: number;
  } = {},
): Promise<AdminListPage<AdminRechargeOrder>> {
  const params = new URLSearchParams({
    limit: String(options.limit ?? 50),
    offset: String(options.offset ?? 0),
  });
  if (options.orderNo) params.set("order_no", options.orderNo);
  if (options.status) params.set("status", options.status);
  if (options.userId) params.set("user_id", options.userId);
  if (options.username) params.set("username", options.username);
  if (options.channel) params.set("channel", options.channel);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  return adminRead(
    options.userId && !options.orderNo
      ? `/api/control/customers/${encodeURIComponent(options.userId)}/recharge-orders?${params}`
      : `/api/control/recharge-orders?${params}`,
    "读取充值订单失败",
  );
}

export async function listAdminWalletTransactions(
  options: {
    userId?: string;
    username?: string;
    type?: string;
    createdFrom?: string;
    createdTo?: string;
    limit?: number;
    offset?: number;
  } = {},
): Promise<AdminListPage<AdminWalletTransaction>> {
  const params = new URLSearchParams({
    limit: String(options.limit ?? 50),
    offset: String(options.offset ?? 0),
  });
  if (options.userId) params.set("user_id", options.userId);
  if (options.username) params.set("username", options.username);
  if (options.type) params.set("type", options.type);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  return adminRead(
    options.userId
      ? `/api/control/customers/${encodeURIComponent(options.userId)}/wallet-transactions?${params}`
      : `/api/control/wallet-transactions?${params}`,
    "读取积分流水失败",
  );
}

// ---------------------------------------------------------------------------
// Session (T09)
// ---------------------------------------------------------------------------

export type AdminActorInfo = {
  user_id: string;
  username: string;
  display_name: string;
  role: string;
  /**
   * 服务端一律返回；类型上保持可选是为了不破坏只关心 role 的既有夹具。
   * 界面只用它决定是否露出「团队与权限」——真正的拦截在服务端（403）。
   */
  is_super_admin?: boolean;
  /** 角色模板与权限点（整改 T41）；旧服务端 / 夹具可能没有，缺失时按角色回退。 */
  template?: string;
  template_label?: string;
  permissions?: string[];
};

export type AdminExchangeResult = {
  session_id: string;
  expires_at: string;
  csrf_token: string;
  actor: AdminActorInfo;
  auth_method: "exchange" | "password";
};

export type AdminSessionInfo = {
  session_id: string;
  expires_at: string;
  last_activity_at: string;
  csrf_token: string | null;
  actor: AdminActorInfo;
  auth_method: "exchange" | "password";
};

export async function loginAdminWithPassword(
  username: string,
  password: string,
): Promise<AdminExchangeResult> {
  const response = await requestControl("/api/control/admin/session/password", {
    method: "POST",
    body: JSON.stringify({ username, password }),
  });
  if (!response.ok) {
    throw await parseActivationError(response, "后台登录失败");
  }
  const payload = (await response.json()) as AdminExchangeResult;
  setAdminCsrfToken(payload.csrf_token);
  return payload;
}

export async function exchangeAdminSession(
  credential: string,
): Promise<AdminExchangeResult> {
  const response = await requestControl("/api/control/admin/session/exchange", {
    method: "POST",
    body: JSON.stringify({ credential }),
  });
  if (!response.ok) {
    throw await parseActivationError(response, "管理登录失败");
  }
  const payload = (await response.json()) as AdminExchangeResult;
  // Memory only — never persisted (No-Go red line).
  setAdminCsrfToken(payload.csrf_token);
  return payload;
}

export async function fetchAdminSession(): Promise<AdminSessionInfo> {
  const response = await requestControl("/api/control/admin/session", {
    method: "GET",
  });
  if (!response.ok) {
    throw await parseActivationError(response, "读取管理会话失败");
  }
  const payload = (await response.json()) as AdminSessionInfo;
  if (payload.csrf_token) {
    setAdminCsrfToken(payload.csrf_token);
  } else {
    clearAdminCsrfToken();
  }
  return payload;
}

export async function recoverAdminPassword(password: string): Promise<void> {
  const csrf = requireCsrfToken();
  const response = await requestControl("/api/control/admin/password", {
    method: "PUT",
    headers: { [CSRF_HEADER]: csrf },
    body: JSON.stringify({ password }),
  });
  if (!response.ok) {
    throw await parseActivationError(response, "设置管理员密码失败");
  }
  clearAdminCsrfToken();
}

/** 已登录管理员自助改密（整改 T17）：必须提供原密码；其它会话随之失效。 */
export async function changeOwnAdminPassword(
  currentPassword: string,
  newPassword: string,
): Promise<void> {
  const csrf = requireCsrfToken();
  const response = await requestControl("/api/control/admin/password/change", {
    method: "POST",
    headers: { [CSRF_HEADER]: csrf },
    body: JSON.stringify({
      current_password: currentPassword,
      new_password: newPassword,
    }),
  });
  if (!response.ok) {
    throw await parseActivationError(response, "修改密码失败");
  }
}

export async function deleteAdminSession(): Promise<void> {
  const csrf = requireCsrfToken();
  const response = await requestControl("/api/control/admin/session", {
    method: "DELETE",
    headers: { [CSRF_HEADER]: csrf },
  });
  if (!response.ok) {
    throw await parseActivationError(response, "退出管理登录失败");
  }
  clearAdminCsrfToken();
}

// ---------------------------------------------------------------------------
// Activation codes (T12)
// ---------------------------------------------------------------------------

export type ActivationCodeListItem = {
  code_id: string;
  batch_id: string;
  masked_code: string;
  status: string;
  bound_user_id: string | null;
  bound_username: string | null;
  issued_at: string | null;
  expires_at?: string;
  created_at?: string;
  archived_at: string | null;
  devices: ActivationCodeDevice[];
  pending_pairings: ActivationCodePendingPairing[];
};

export type ActivationCodePendingPairing = {
  pairing_request_id: string;
  display_name: string;
  platform: string;
  status: "PENDING" | "APPROVED";
  created_at: string;
  expires_at: string;
};

export type ActivationCodeDevice = {
  device_id: string;
  slot_no: number;
  display_name: string | null;
  platform: string;
  status: string;
  bound_at: string | null;
  last_active_at: string | null;
  unbound_at: string | null;
  revoked_at: string | null;
};

export type ActivationCodePage = {
  items: ActivationCodeListItem[];
  total: number;
  limit: number;
  offset: number;
};

export type ActivationBatchResult = {
  batch_id: string;
  name: string;
  face_value_fen: number;
  unit_price_fen_snapshot: number;
  credits_snapshot: number;
  quantity: number;
  activation_expires_at: string;
  status: string;
  created_by_user_id: string;
  request_id: string;
};

export type ActivationGenerateResult = {
  batch_id: string;
  export_id: string;
  expires_at: string;
  codes: Array<{ code_id: string; masked_code: string }>;
  request_id: string;
};

export type ActivationDownloadResult = {
  export_id: string;
  batch_id: string;
  codes: string[];
  downloaded_at: string;
  request_id: string;
};

export type ActivationDeliverResult = {
  code_id: string;
  status: string;
  delivery_id: string;
  request_id: string;
};

export type ActivationCodeMutationResult = {
  code_id: string;
  status: string;
  request_id: string;
};

export type ActivationCodeArchiveResult = {
  code_id: string;
  archived_at: string;
  request_id: string;
};

export type PairingAdminResult = {
  pairing_id: string;
  status: string;
  outcome?: string;
  replaced_device_id?: string;
  request_id: string;
};

export type ActivationCodeRevealResult = {
  code_id: string;
  activation_code: string;
  masked_code: string;
  request_id: string;
};

export type SoftwareLicense = {
  id: string;
  masked_code: string;
  activation_expires_at: string | null;
  authorization_years: number;
  username: string | null;
  authorized_until: string | null;
  expired: boolean;
  can_reveal: boolean;
};

export function getSoftwareLicenses(
  search: string,
  limit: number,
  offset: number,
) {
  const query = new URLSearchParams({
    search,
    limit: String(limit),
    offset: String(offset),
  });
  return adminRead<{
    items: SoftwareLicense[];
    total: number;
    auto_extend: boolean;
  }>(`/api/control/software-licenses?${query}`, "读取软件授权失败");
}

export function issueSoftwareLicense(
  fields: { authorization_years: number; activation_expires_at: string },
  key: string,
) {
  return adminWrite<{ id: string }>(
    "/api/control/software-licenses",
    fields,
    "生成软件激活码",
    "生成激活码失败",
    key,
  );
}

export function updateSoftwareActivationPolicy(
  enabled: boolean,
  reason: string,
  key: string,
) {
  return adminWrite<{ auto_extend: boolean }>(
    "/api/control/software-licenses/activation-policy",
    { auto_extend: enabled },
    reason,
    "保存自动延期设置失败",
    key,
    "PATCH",
  );
}

export function revealSoftwareLicense(id: string, key: string) {
  return adminWrite<{ activation_code: string }>(
    `/api/control/software-licenses/${encodeURIComponent(id)}/reveal`,
    {},
    "复制软件激活码",
    "读取激活码失败",
    key,
  );
}

export function renewSoftwareLicense(id: string, reason: string, key: string) {
  return adminWrite<{ authorized_until: string }>(
    `/api/control/software-licenses/${encodeURIComponent(id)}/renew`,
    {},
    reason,
    "续费失败",
    key,
  );
}

export async function createActivationCodeBatch(
  input: {
    name: string;
    face_value_fen: number;
    credits: number;
    quantity: number;
    activation_expires_at: string;
    confirm_grant?: boolean;
    reason: string;
  },
  idempotencyKey?: string,
): Promise<ActivationBatchResult> {
  return adminWrite<ActivationBatchResult>(
    "/api/control/activation-code-batches",
    {
      name: input.name,
      face_value_fen: input.face_value_fen,
      credits: input.credits,
      quantity: input.quantity,
      activation_expires_at: input.activation_expires_at,
      confirm_grant: input.confirm_grant ?? false,
    },
    input.reason,
    "创建激活码批次失败",
    idempotencyKey,
  );
}

export async function generateActivationCodes(
  batchId: string,
  quantity: number,
  reason: string,
  idempotencyKey?: string,
  autoIssue = false,
): Promise<ActivationGenerateResult> {
  return adminWrite<ActivationGenerateResult>(
    `/api/control/activation-code-batches/${encodeURIComponent(batchId)}/generate`,
    autoIssue ? { quantity, auto_issue: true } : { quantity },
    reason,
    "生成激活码失败",
    idempotencyKey,
  );
}

export async function downloadActivationCodeExport(
  exportId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationDownloadResult> {
  return adminWrite<ActivationDownloadResult>(
    `/api/control/activation-code-exports/${encodeURIComponent(exportId)}/download`,
    {},
    reason,
    "下载明文码失败",
    idempotencyKey,
  );
}

export async function listActivationCodes({
  batch_id,
  status,
  search,
  include_archived,
  limit = 50,
  offset = 0,
}: {
  batch_id?: string;
  status?: string;
  /** 服务端搜索：匹配掩码码或绑定用户名（A9）。 */
  search?: string;
  /** C7：true 时回看已归档码（归档只隐藏，不删史）。 */
  include_archived?: boolean;
  limit?: number;
  offset?: number;
} = {}): Promise<ActivationCodePage> {
  const query = new URLSearchParams();
  if (batch_id) {
    query.set("batch_id", batch_id);
  }
  if (status) {
    query.set("status", status);
  }
  if (search) {
    query.set("search", search);
  }
  if (include_archived) {
    query.set("include_archived", "true");
  }
  query.set("limit", String(limit));
  query.set("offset", String(offset));
  const response = await requestControl(
    `/api/control/activation-codes?${query}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取激活码列表失败");
  }
  return (await response.json()) as ActivationCodePage;
}

export async function revealActivationCode(
  codeId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationCodeRevealResult> {
  return adminWrite<ActivationCodeRevealResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/reveal`,
    {},
    reason,
    "读取激活码失败",
    idempotencyKey,
  );
}

export async function deliverActivationCode(
  codeId: string,
  input: {
    channel: string;
    external_order_ref?: string;
    recipient_ref?: string;
    reason: string;
  },
  idempotencyKey?: string,
): Promise<ActivationDeliverResult> {
  return adminWrite<ActivationDeliverResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/deliver`,
    {
      channel: input.channel,
      external_order_ref: input.external_order_ref || undefined,
      recipient_ref: input.recipient_ref || undefined,
    },
    input.reason,
    "发放激活码失败",
    idempotencyKey,
  );
}

export async function suspendActivationCode(
  codeId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationCodeMutationResult> {
  return adminWrite<ActivationCodeMutationResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/suspend`,
    {},
    reason,
    "暂停激活码失败",
    idempotencyKey,
  );
}

export async function resumeActivationCode(
  codeId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationCodeMutationResult> {
  return adminWrite<ActivationCodeMutationResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/resume`,
    {},
    reason,
    "恢复激活码失败",
    idempotencyKey,
  );
}

export async function revokeActivationCode(
  codeId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationCodeMutationResult> {
  return adminWrite<ActivationCodeMutationResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/revoke`,
    {},
    reason,
    "作废激活码失败",
    idempotencyKey,
  );
}

export async function archiveActivationCode(
  codeId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<ActivationCodeArchiveResult> {
  return adminWrite<ActivationCodeArchiveResult>(
    `/api/control/activation-codes/${encodeURIComponent(codeId)}/archive`,
    {},
    reason,
    "删除激活码失败",
    idempotencyKey,
  );
}

export async function approveDevicePairing(
  pairingId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<PairingAdminResult> {
  return adminWrite<PairingAdminResult>(
    `/api/control/device-pairings/${encodeURIComponent(pairingId)}/approve`,
    {},
    reason,
    "批准设备配对失败",
    idempotencyKey,
  );
}

export async function replaceDeviceForPairing(
  pairingId: string,
  replaceDeviceId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<PairingAdminResult> {
  return adminWrite<PairingAdminResult>(
    `/api/control/device-pairings/${encodeURIComponent(pairingId)}/replace-device`,
    { replace_device_id: replaceDeviceId },
    reason,
    "更换设备失败",
    idempotencyKey,
  );
}

// ---------------------------------------------------------------------------
// Deterministic operator-facing messages
// ---------------------------------------------------------------------------

const CODE_MESSAGES: Record<string, string> = {
  EXCHANGE_CREDENTIAL_INVALID: "交换凭据无效或已过期，请重新获取",
  EXCHANGE_CREDENTIAL_REUSED: "交换凭据已被使用，请重新获取",
  ADMIN_ACTOR_INVALID: "操作员账号不可用",
  ADMIN_ROLE_REQUIRED: "仅管理员或审计员可登录管理端",
  ADMIN_LOGIN_INVALID: "管理员账号或密码错误",
  ADMIN_PASSWORD_INVALID: "密码需为 12 至 128 个字符",
  ADMIN_PASSWORD_CURRENT_INVALID: "原密码不正确",
  ADMIN_PASSWORD_UNCHANGED: "新密码不能与原密码相同",
  ADMIN_PASSWORD_RECOVERY_REQUIRED: "请先使用一次性恢复凭据验证身份",
  ADMIN_PASSWORD_RECOVERY_ONLY: "请先设置密码，再使用账号和密码登录后台",
  ADMIN_SESSION_INVALID: "会话已失效，请重新登录",
  ADMIN_SESSION_EXPIRED: "会话已过期，请重新登录",
  ADMIN_SESSIONS_UNAVAILABLE: "管理会话服务暂不可用，请稍后重试",
  ADMIN_CSRF_REQUIRED: "缺少 CSRF 令牌，请重新登录",
  ADMIN_CSRF_INVALID: "CSRF 令牌不匹配，请重新登录",
  ADMIN_CSRF_UNAVAILABLE: "管理登录令牌缺失，请重新登录后再执行写操作",
  AUDITOR_READ_ONLY: "审计员只读，无法执行写操作",
  IDEMPOTENCY_KEY_REQUIRED: "缺少幂等键，请重试",
  IDEMPOTENCY_CONFLICT: "幂等键冲突：该键已被其他请求使用",
  CONFIRMATION_REQUIRED: "服务端要求显式确认，请勾选确认后重试",
  REASON_REQUIRED: "服务端要求填写操作原因，请补充后重试",
  BATCH_VALIDATION_FAILED: "批次参数校验失败，请检查后重试",
  BATCH_NOT_FOUND: "批次不存在",
  BATCH_NOT_OPEN: "批次已关闭，无法生成激活码",
  BATCH_BUDGET_EXCEEDED: "生成数量超出批次预算",
  ACTIVATION_KEYS_UNAVAILABLE: "激活码密钥未配置，请联系运维",
  ACTIVATION_DETAILS_UNAVAILABLE: "激活码详情暂时无法读取，请稍后重试",
  ACTIVATION_SERVICE_UNAVAILABLE: "激活码服务暂不可用，请稍后重试",
  EXPORT_NOT_FOUND: "导出包不存在",
  EXPORT_ALREADY_DOWNLOADED: "该导出包已被下载过，无法再次下载",
  EXPORT_EXPIRED: "该导出包已过期，请重新生成",
  CODE_NOT_FOUND: "激活码不存在",
  CODE_TRANSITION_INVALID: "当前状态不允许该操作",
  CODE_NOT_ACTIVATED: "仅已激活的激活码可以恢复",
  DELIVERY_VALIDATION_FAILED: "发放参数校验失败，请检查后重试",
};

export function adminActivationErrorMessage(
  cause: unknown,
  fallback: string,
  overrides: Record<string, string> = {},
): string {
  if (cause instanceof AdminActivationError) {
    const code = cause.code ?? "";
    const mapped = overrides[code] ?? CODE_MESSAGES[code];
    if (mapped) {
      return mapped;
    }
    return cause.message.trim() || fallback;
  }
  if (cause instanceof Error && cause.message.trim()) {
    return cause.message;
  }
  return fallback;
}

// ---------------------------------------------------------------------------
// T33 — Customer management APIs (ADM-02)
// ---------------------------------------------------------------------------

export const AdminCustomerError = AdminControlError;

export interface CustomerListItem {
  user_id: string;
  username: string;
  display_name?: string;
  created_at: string;
  activation_code_id?: string;
  activation_code: string;
  status: string;
  account_active?: boolean;
  activation_status?: string | null;
  available_credits?: number;
  reserved_credits?: number;
  device_slots_used?: number;
  device_slots_total?: number | null;
  generation_total?: number;
  generation_succeeded?: number;
  generation_failed?: number;
  generation_in_progress?: number;
  generation_attention?: number;
  credits_spent?: number;
  /** 客户标注（方案 P2-3）：空标注不落行，故缺省即「未标注」。 */
  tags?: string[];
  note?: string;
  owner_user_id?: string;
  owner_username?: string;
  /** 经营字段（方案 P1 客户管理）：列表直接展示。 */
  total_recharge_fen?: number;
  last_active_at?: string;
  month_consumed_credits?: number;
  current_benefit?: string;
  generation_total_30d?: number;
  generation_succeeded_30d?: number;
  generation_failed_30d?: number;
  generation_failed_7d?: number;
  success_rate_30d?: number | null;
  low_balance?: boolean | null;
}

export interface CustomerListResponse {
  items: CustomerListItem[];
  total: number;
  limit: number;
  offset: number;
  attention_counts?: {
    low_balance: number | null;
    recent_failure: number;
    inactive: number;
  };
  low_balance_threshold?: number | null;
}

export interface CustomerListOptions {
  userId?: string;
  limit?: number;
  offset?: number;
  /** 关键字而非严格用户名：服务端同时匹配 username 与 display_name（公司名称）。 */
  username_filter?: string;
  status?: string;
  createdFrom?: string;
  createdTo?: string;
  balanceMin?: number;
  balanceMax?: number;
  /** 排序（方案 P1）：激活时间（默认）/ 累计充值 / 本月消耗 / 最近活跃。 */
  sort?: "activated" | "recharge" | "month_consumed" | "last_active";
  direction?: "asc" | "desc";
  attention?: "low_balance" | "recent_failure" | "inactive" | "";
  lowBalanceThreshold?: number;
  /** 按标签 / 负责人筛选（整改 T30）；负责人传 "none" 表示未分配。 */
  tag?: string;
  ownerUserId?: string;
}

/**
 * Fetch the customer list with the management-wide limit/offset contract (A5).
 *
 * GET /api/control/customers?limit=&offset=&username=
 *
 * ``username`` 的实际语义是关键字：服务端写成 ``u.username ILIKE %s OR
 * u.display_name ILIKE %s``，所以「按公司名识别账号」也走同一个参数。
 */
export async function listCustomers(
  options: CustomerListOptions = {},
): Promise<CustomerListResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  if (options.username_filter) params.set("username", options.username_filter);
  if (options.userId) params.set("user_id", options.userId);
  if (options.status) params.set("status", options.status);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  if (options.balanceMin !== undefined)
    params.set("balance_min", String(options.balanceMin));
  if (options.balanceMax !== undefined)
    params.set("balance_max", String(options.balanceMax));
  if (options.sort && options.sort !== "activated")
    params.set("sort", options.sort);
  if (options.direction) params.set("direction", options.direction);
  if (options.attention) params.set("attention", options.attention);
  if (options.lowBalanceThreshold !== undefined)
    params.set("low_balance_threshold", String(options.lowBalanceThreshold));
  if (options.tag) params.set("tag", options.tag);
  if (options.ownerUserId) params.set("owner_user_id", options.ownerUserId);

  const response = await requestControl(
    `/api/control/customers?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    throw await parseActivationError(response, "读取客户列表失败");
  }

  return response.json() as Promise<CustomerListResponse>;
}

/** 客户暂停 / 恢复（方案 P1 客户管理第 4 主操作）：
 *  暂停只禁止新登录与新任务并吊销当前会话，余额不动。走完整写契约。 */
export async function suspendCustomer(
  userId: string,
  reason: string,
  idempotencyKey: string,
): Promise<{ user_id: string; is_active: number; session_revoked: boolean }> {
  return adminWrite(
    `/api/control/customers/${encodeURIComponent(userId)}/suspend`,
    {},
    reason,
    "暂停客户失败",
    idempotencyKey,
  );
}

export async function resumeCustomer(
  userId: string,
  reason: string,
  idempotencyKey: string,
): Promise<{ user_id: string; is_active: number }> {
  return adminWrite(
    `/api/control/customers/${encodeURIComponent(userId)}/resume`,
    {},
    reason,
    "恢复客户失败",
    idempotencyKey,
  );
}

// ---------------------------------------------------------------------------
// 价格试算（方案 P1 价格与套餐）：POST /api/control/billing/quote
// ---------------------------------------------------------------------------

export type BillingQuoteResult = {
  service: string;
  label: string;
  units: string;
  unit: "second" | "image" | "call";
  credits: string;
  unit_credits: string;
  final_unit_credits?: string;
  unit_nominal_fen?: string | null;
  unit_rounding?: string;
  consumption_rounding?: string;
  customer_charge_allowed?: boolean;
  billing_enabled?: boolean;
  discount_kind?: "manual" | "recharge_package" | "global" | "none";
  discount_basis_points?: number | null;
  discount_rate?: string | null;
  discount_source?: string | null;
  nominal_fen: string | null;
  cost_fen: string | null;
  gross_fen: string | null;
  request_id?: string;
};

/** 价格试算是读取，审计员可用；不携带写契约或改动客户权益。 */
export async function submitBillingQuote(input: {
  service: string;
  units: number;
  userId?: string;
}): Promise<BillingQuoteResult> {
  const query = new URLSearchParams({
    service: input.service,
    units: String(input.units),
  });
  if (input.userId) query.set("user_id", input.userId);
  return adminRead(
    `/api/control/billing/quote?${query.toString()}`,
    "试算失败",
  );
}

export interface CustomerUnitPrice {
  user_id: string;
  unit_price_fen: number;
  custom_unit_price_fen: number | null;
  default_unit_price_fen: number;
  min_recharge_fen: number;
  recharge_step_fen: number;
  updated_at: string | null;
  request_id: string | null;
}

/** Read the effective sale price for one activated customer. */
export async function fetchCustomerUnitPrice(
  userId: string,
): Promise<CustomerUnitPrice> {
  const response = await requestControl(
    `/api/control/customers/${encodeURIComponent(userId)}/unit-price`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取客户单价失败");
  }
  return response.json() as Promise<CustomerUnitPrice>;
}

/**
 * Set a customer's sale price in fen, or pass null to restore the global
 * default. The internal cost/base price is deliberately not consulted.
 */
export async function updateCustomerUnitPrice(
  userId: string,
  unitPriceFen: number | null,
  reason: string,
  idempotencyKey: string = newIdempotencyKey(),
): Promise<CustomerUnitPrice> {
  const csrf = requireCsrfToken();
  const response = await requestControl(
    `/api/control/customers/${encodeURIComponent(userId)}/unit-price`,
    {
      method: "PUT",
      headers: {
        [CSRF_HEADER]: csrf,
        [IDEMPOTENCY_KEY_HEADER]: idempotencyKey,
      },
      body: JSON.stringify({
        confirm: true,
        reason,
        unit_price_fen: unitPriceFen,
      }),
    },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "保存客户单价失败");
  }
  return response.json() as Promise<CustomerUnitPrice>;
}

// ---------------------------------------------------------------------------
// P2-3 — Customer annotations (tags / note / owner)
// ---------------------------------------------------------------------------

/**
 * 客户标注（方案 P2-3）。无行时服务端返回零值 payload（空标签 / 空备注 /
 * 无负责人），前端不需要区分「没标过」与「被清空」。
 */
export interface CustomerAnnotation {
  user_id: string;
  tags: string[];
  note: string;
  owner_user_id: string;
  owner_username: string;
  updated_by_user_id: string;
  updated_at: string;
  request_id: string | null;
}

export interface CustomerOwnerCandidate {
  user_id: string;
  username: string;
  display_name: string;
}

/** Read one customer's annotation; a missing row degrades to zero values. */
export async function fetchCustomerAnnotation(
  userId: string,
): Promise<CustomerAnnotation> {
  return adminRead<CustomerAnnotation>(
    `/api/control/customers/${encodeURIComponent(userId)}/annotation`,
    "读取客户标注失败",
  );
}

/**
 * 负责人候选：启用中的管理员账号（服务端排除审计员——审计员只读，
 * 不成为负责人）。
 */
export async function listCustomerOwnerCandidates(): Promise<{
  items: CustomerOwnerCandidate[];
}> {
  return adminRead<{ items: CustomerOwnerCandidate[] }>(
    "/api/control/customers/owner-candidates",
    "读取负责人候选失败",
  );
}

/** 已用过的标签及使用客户数：列表筛选与批量打标签的候选。 */
export async function listCustomerTags(): Promise<{
  items: Array<{ tag: string; count: number }>;
}> {
  return adminRead("/api/control/customers/tags", "读取标签失败");
}

export interface BatchAnnotationResult {
  results: Array<{ user_id: string; ok: boolean; message: string }>;
  succeeded: number;
  failed: number;
}

/**
 * 批量标注（整改 T30）：对多名客户增量加 / 去标签、改负责人，逐户返回结果。
 * setOwner=false 表示不动负责人；setOwner=true 且 ownerUserId=null 表示清空。
 */
export function batchAnnotateCustomers(
  input: {
    userIds: string[];
    addTags: string[];
    removeTags: string[];
    setOwner: boolean;
    ownerUserId: string | null;
  },
  reason: string,
  idempotencyKey?: string,
): Promise<BatchAnnotationResult> {
  return adminWrite<BatchAnnotationResult>(
    "/api/control/customers/batch-annotation",
    {
      user_ids: input.userIds,
      add_tags: input.addTags,
      remove_tags: input.removeTags,
      set_owner: input.setOwner,
      owner_user_id: input.ownerUserId,
    },
    reason,
    "批量标注失败",
    idempotencyKey,
  );
}

/**
 * 整体替换一条客户标注：三字段一律覆盖；全空收缩为删除整行（服务端语义，
 * 空标注不落行）。reason 必填（写契约四段之一），旧值 / 新值一并入审计。
 */
export function updateCustomerAnnotation(
  userId: string,
  fields: { tags: string[]; note: string; owner_user_id: string | null },
  reason: string,
  idempotencyKey?: string,
): Promise<CustomerAnnotation> {
  return adminWrite<CustomerAnnotation>(
    `/api/control/customers/${encodeURIComponent(userId)}/annotation`,
    fields,
    reason,
    "保存客户标注失败",
    idempotencyKey,
    "PUT",
  );
}

// ---------------------------------------------------------------------------
// T33 — Device management APIs (ADM-02)
// ---------------------------------------------------------------------------

export const AdminDeviceError = AdminControlError;

export interface DeviceListItem {
  device_id: string;
  activation_code_id: string | null;
  user_id: string;
  slot_no: number;
  display_name: string | null;
  platform: string;
  status: string;
  bound_at: string | null;
  unbound_at: string | null;
  revoked_at: string | null;
  username?: string;
  activation_code?: string;
  last_heartbeat_at?: string | null;
  online?: boolean;
  company_name?: string;
  session_id?: string | null;
  session_epoch?: number | null;
  first_bound_at?: string | null;
  last_active_at?: string | null;
}

export interface DeviceSummary {
  bound: number;
  online: number;
  revoked_today: number;
  unbound: number;
  online_customers?: number;
  at_slot_limit?: number;
  frequent_swaps_24h?: number;
}

export interface DeviceListResponse {
  items: DeviceListItem[];
  total: number;
  limit: number;
  offset: number;
  summary?: DeviceSummary;
}

export interface DeviceListOptions {
  status?: string;
  platform?: string;
  userId?: string;
  limit?: number;
  offset?: number;
  keyword?: string;
  attention?: "online" | "offline" | "at_slot_limit" | "frequent_swaps_24h";
}

/**
 * Fetch the device list with offset-based pagination.
 *
 * GET /api/control/devices?status=&limit=&offset=
 */
export async function listDevices(
  options: DeviceListOptions = {},
): Promise<DeviceListResponse> {
  const params = new URLSearchParams();
  if (options.status) params.set("status", options.status);
  if (options.platform) params.set("platform", options.platform);
  if (options.userId) params.set("user_id", options.userId);
  if (options.keyword) params.set("keyword", options.keyword);
  if (options.attention) params.set("attention", options.attention);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));

  const response = await requestControl(
    `/api/control/devices?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    throw await parseActivationError(response, "读取设备列表失败");
  }

  return response.json() as Promise<DeviceListResponse>;
}

export interface DeviceOperationResult {
  device_id: string;
  status: "UNBOUND" | "REVOKED";
  outcome: string;
  request_id: string;
}

export async function unbindDevice(
  deviceId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<DeviceOperationResult> {
  return adminWrite<DeviceOperationResult>(
    `/api/control/devices/${encodeURIComponent(deviceId)}/unbind`,
    {},
    reason,
    "解绑设备失败",
    idempotencyKey,
  );
}

export async function revokeDeviceCredential(
  deviceId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<DeviceOperationResult> {
  return adminWrite<DeviceOperationResult>(
    `/api/control/devices/${encodeURIComponent(deviceId)}/revoke-credential`,
    {},
    reason,
    "永久禁用设备失败",
    idempotencyKey,
  );
}

// ---------------------------------------------------------------------------
// T33 — Adjustment history APIs (ADM-02)
// ---------------------------------------------------------------------------

export const AdminAdjustmentError = AdminControlError;

export interface AdjustmentListItem {
  adjustment_id: string;
  order_id: string;
  admin_user_id: string;
  source_document_type: string;
  source_document_ref: string;
  reason: string;
  request_id: string;
  created_at: string;
  amount_fen: number;
  credits: number;
  pricing_scope: string;
  status: string;
  admin_username?: string;
  target_user_id?: string;
  target_username?: string;
  target_display_name?: string;
  balance_before?: number | null;
  balance_after?: number | null;
}

export interface GlobalAdjustmentListOptions extends AdjustmentListOptions {
  actorUsername?: string;
  targetUsername?: string;
  sourceDocumentType?: string;
  createdFrom?: string;
  createdTo?: string;
}

export async function listAllAdminAdjustments(
  options: GlobalAdjustmentListOptions = {},
): Promise<AdjustmentListResponse> {
  const params = new URLSearchParams();
  if (options.actorUsername)
    params.set("actor_username", options.actorUsername);
  if (options.targetUsername)
    params.set("target_username", options.targetUsername);
  if (options.sourceDocumentType)
    params.set("source_document_type", options.sourceDocumentType);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  return adminRead<AdjustmentListResponse>(
    `/api/control/adjustments?${params.toString()}`,
    "读取调账记录失败",
  );
}

export interface AdjustmentListResponse {
  items: AdjustmentListItem[];
  total: number;
  limit: number;
  offset: number;
}

// --- M2 公告与消息中心（ADM-09）---------------------------------------------

export interface AnnouncementItem {
  id: string;
  title: string;
  body: string;
  tone: string;
  tone_label: string;
  starts_at: string;
  ends_at: string;
  pinned: boolean;
  created_by: string;
  created_at: string;
  read_count: number;
  live: boolean;
  /** 管理端清单：scheduled 待生效 / live 生效中 / ended 已结束。 */
  status?: "scheduled" | "live" | "ended";
  read?: boolean;
}

export interface AnnouncementPage {
  items: AnnouncementItem[];
  total: number;
  /** 触达率分母：当前启用的客户数。 */
  audience_total: number;
  limit: number;
  offset: number;
}

export async function listAnnouncements(
  options: { includeOffline?: boolean; limit?: number; offset?: number } = {},
): Promise<AnnouncementPage> {
  const params = new URLSearchParams();
  if (options.includeOffline === false) params.set("include_offline", "false");
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  const query = params.toString();
  return adminRead(
    `/api/control/announcements${query ? `?${query}` : ""}`,
    "读取公告失败",
  );
}

export async function createAnnouncement(input: {
  title: string;
  body: string;
  tone: string;
  pinned: boolean;
  startsAt?: string;
  endsAt?: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string }> {
  return adminWrite(
    "/api/control/announcements",
    {
      title: input.title,
      body: input.body,
      tone: input.tone,
      pinned: input.pinned,
      starts_at: input.startsAt ?? "",
      ends_at: input.endsAt ?? "",
    },
    input.reason,
    "发布公告失败",
    input.idempotencyKey,
  );
}

export async function updateAnnouncement(input: {
  id: string;
  pinned?: boolean;
  title?: string;
  body?: string;
  tone?: string;
  startsAt?: string;
  endsAt?: string;
  /** 把失效时间改回「不限」；endsAt 留空只表示不修改。 */
  clearEndsAt?: boolean;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string }> {
  return adminWrite(
    `/api/control/announcements/${encodeURIComponent(input.id)}`,
    {
      title: input.title ?? "",
      body: input.body ?? "",
      tone: input.tone ?? "",
      pinned: input.pinned ?? null,
      starts_at: input.startsAt ?? "",
      ends_at: input.endsAt ?? "",
      clear_ends_at: input.clearEndsAt ?? false,
    },
    input.reason,
    "修改公告失败",
    input.idempotencyKey,
    "PATCH",
  );
}

export async function deleteAnnouncement(input: {
  id: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string; deleted: boolean }> {
  return adminWrite(
    `/api/control/announcements/${encodeURIComponent(input.id)}`,
    {},
    input.reason,
    "下线公告失败",
    input.idempotencyKey,
    "DELETE",
  );
}

// --- IA 改版第 5 项：平台培训素材库-------------------------------------------

export type TrainingMaterialKind = "video" | "audio" | "image" | "doc";

export interface TrainingMaterialItem {
  id: string;
  title: string;
  description: string;
  kind: TrainingMaterialKind;
  kind_label: string;
  content_type: string;
  file_suffix: string;
  size_bytes: number;
  tags: string[];
  sort_order: number;
  visible: boolean;
  download_count: number;
  /** 上传时已生成自动封面；无封面行在列表卡上回退类型占位。 */
  has_cover: boolean;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface TrainingMaterialPage {
  items: TrainingMaterialItem[];
  tag_facet: string[];
  total: number;
  limit: number;
  offset: number;
}

export async function listTrainingMaterials(
  options: {
    includeHidden?: boolean;
    kind?: string;
    tag?: string;
    /** 标题/说明模糊搜索（服务端 ILIKE）。 */
    search?: string;
    limit?: number;
    offset?: number;
  } = {},
): Promise<TrainingMaterialPage> {
  const params = new URLSearchParams();
  if (options.includeHidden === false) params.set("include_hidden", "false");
  if (options.kind) params.set("kind", options.kind);
  if (options.tag) params.set("tag", options.tag);
  if (options.search?.trim()) params.set("search", options.search.trim());
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  const query = params.toString();
  return adminRead(
    `/api/control/training-materials${query ? `?${query}` : ""}`,
    "读取培训素材失败",
  );
}

/** 展示配置（KV）：管理端读写，客户端只读白名单键。 */
export async function getDisplaySetting(
  key: string,
): Promise<{ key: string; value: string }> {
  return adminRead(
    `/api/admin/settings/display/${encodeURIComponent(key)}`,
    "读取展示配置失败",
  );
}

export async function updateDisplaySetting(input: {
  key: string;
  value: string;
  reason: string;
}): Promise<{ key: string; value: string }> {
  return adminWrite(
    `/api/admin/settings/display/${encodeURIComponent(input.key)}`,
    { value: input.value },
    input.reason,
    "更新展示配置失败",
    undefined,
    "PUT",
  );
}

export async function updateTrainingMaterial(input: {
  id: string;
  title?: string;
  description?: string;
  tags?: string[];
  sortOrder?: number;
  visible?: boolean;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string }> {
  return adminWrite(
    `/api/control/training-materials/${encodeURIComponent(input.id)}`,
    {
      title: input.title ?? "",
      description: input.description ?? "",
      tags: input.tags ?? null,
      sort_order: input.sortOrder ?? null,
      visible: input.visible ?? null,
    },
    input.reason,
    "修改培训素材失败",
    input.idempotencyKey,
    "PATCH",
  );
}

export async function deleteTrainingMaterial(input: {
  id: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string; deleted: boolean }> {
  return adminWrite(
    `/api/control/training-materials/${encodeURIComponent(input.id)}`,
    {},
    input.reason,
    "删除培训素材失败",
    input.idempotencyKey,
    "DELETE",
  );
}

/** 管理端复制用直链（30 分钟时效）：分享给客户前复制，到期后重取即可。 */
export async function fetchTrainingMaterialDirectLink(
  materialId: string,
): Promise<{
  url: string;
  expires_at: string;
  title: string;
  file_suffix: string;
}> {
  return adminRead(
    `/api/control/training-materials/${encodeURIComponent(materialId)}/direct-link`,
    "获取直链失败",
  );
}

/** 管理端批量封面直链（30 分钟时效）：核对上传素材的自动封面生成结果。
 *
 * 只读签发不走 adminWrite 的写契约信封，但管理端 POST 仍必须显式携带
 * CSRF（历史事故：裸 POST 被 CSRF 中间件拒为「请重新登录」）。
 */
export async function fetchTrainingMaterialCoverUrls(
  materialIds: string[],
): Promise<Record<string, string>> {
  if (materialIds.length === 0) return {};
  const response = await requestControl(
    "/api/control/training-materials/cover-urls",
    {
      method: "POST",
      headers: { [CSRF_HEADER]: requireCsrfToken() },
      body: JSON.stringify({ ids: materialIds }),
    },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "获取封面地址失败");
  }
  const result = (await response.json()) as { urls?: Record<string, string> };
  return result.urls ?? {};
}

// 浏览器上传要覆盖慢速办公网络以及服务端接收完文件后转存 COS 的时间。
// 按 256 KiB/s 估算传输时间，再预留 10 分钟处理窗口，避免 2 GiB 文件被旧的
// 固定 10 分钟客户端超时提前中断。
const TRAINING_UPLOAD_MIN_BYTES_PER_SECOND = 256 * 1024;
const TRAINING_UPLOAD_PROCESSING_BUFFER_MS = 10 * 60 * 1000;
const TRAINING_UPLOAD_SESSION_REFRESH_INTERVAL_MS = 10 * 60 * 1000;
const TRAINING_UPLOAD_SESSION_REFRESH_TIMEOUT_MS = 5_000;

function trainingUploadTimeoutMs(sizeBytes: number): number {
  const transferMs =
    Math.ceil(sizeBytes / TRAINING_UPLOAD_MIN_BYTES_PER_SECOND) * 1000;
  return TRAINING_UPLOAD_PROCESSING_BUFFER_MS + transferMs;
}

function trainingUploadSessionActivity(csrfAtStart: string): {
  noteProgress: (loadedBytes: number) => void;
  stop: () => void;
} {
  let stopped = false;
  let lastLoadedBytes = 0;
  let lastRefreshAt = 0;
  let activeRefresh: AbortController | null = null;

  const refresh = () => {
    if (
      stopped ||
      activeRefresh !== null ||
      getAdminCsrfToken() !== csrfAtStart
    ) {
      return;
    }
    lastRefreshAt = Date.now();
    const controller = new AbortController();
    activeRefresh = controller;
    const timeout = window.setTimeout(
      () => controller.abort(),
      TRAINING_UPLOAD_SESSION_REFRESH_TIMEOUT_MS,
    );
    // 这个 GET 在服务端只读取当前会话并刷新活动时间。响应里的 CSRF 不消费，
    // 401/网络失败也不触发全局会话处理，避免迟到响应污染后来登录的会话。
    void fetch(`${apiBaseUrl()}/api/control/admin/session`, {
      method: "GET",
      credentials: "include",
      cache: "no-store",
      signal: controller.signal,
    })
      .catch(() => undefined)
      .finally(() => {
        window.clearTimeout(timeout);
        if (activeRefresh === controller) activeRefresh = null;
      });
  };

  refresh();
  return {
    noteProgress(loadedBytes) {
      if (stopped || loadedBytes <= lastLoadedBytes) return;
      lastLoadedBytes = loadedBytes;
      if (
        Date.now() - lastRefreshAt >=
        TRAINING_UPLOAD_SESSION_REFRESH_INTERVAL_MS
      ) {
        refresh();
      }
    },
    stop() {
      stopped = true;
      activeRefresh?.abort();
      activeRefresh = null;
    },
  };
}

/** 上传走 XHR（fetch 无上传进度）；大视频的进度条是运营的必要反馈。
 * 写契约的 confirm/reason 与 Idempotency-Key 以 multipart 表单 + 头送达，
 * 与后端 TrainingMaterialCreateContract 的服务端组包口径一致。 */
export function uploadTrainingMaterial(input: {
  file: File;
  title: string;
  description: string;
  tags: string[];
  sortOrder: number;
  visible: boolean;
  reason: string;
  idempotencyKey?: string;
  onProgress?: (percent: number) => void;
}): Promise<{ id: string }> {
  return new Promise((resolve, reject) => {
    const csrf = requireCsrfToken();
    const form = new FormData();
    form.set("file", input.file, input.file.name);
    form.set("title", input.title);
    form.set("description", input.description);
    form.set("tags", JSON.stringify(input.tags));
    form.set("sort_order", String(input.sortOrder));
    form.set("visible", input.visible ? "true" : "false");
    form.set("confirm", "true");
    form.set("reason", input.reason);
    const request = new XMLHttpRequest();
    request.open("POST", `${apiBaseUrl()}/api/control/training-materials`);
    request.withCredentials = true;
    request.timeout = trainingUploadTimeoutMs(input.file.size);
    request.setRequestHeader(CSRF_HEADER, csrf);
    request.setRequestHeader(
      IDEMPOTENCY_KEY_HEADER,
      input.idempotencyKey ?? newIdempotencyKey(),
    );
    const sessionActivity = trainingUploadSessionActivity(csrf);
    request.upload.onprogress = (event) => {
      sessionActivity.noteProgress(event.loaded);
      if (event.lengthComputable && event.total > 0) {
        // 100% 会让界面进入服务端保存阶段，传输中不能提前进位。
        input.onProgress?.(
          Math.min(100, Math.floor((event.loaded / event.total) * 100)),
        );
      }
    };
    request.onload = () => {
      sessionActivity.stop();
      if (request.status >= 200 && request.status < 300) {
        try {
          resolve(JSON.parse(request.responseText) as { id: string });
        } catch {
          resolve({ id: "" });
        }
        return;
      }
      void parseActivationError(
        new Response(request.responseText, {
          status: request.status,
          headers: { "content-type": "application/json" },
        }),
        "上传培训素材失败",
      ).then(reject, () => reject(new Error("上传培训素材失败")));
    };
    request.onerror = () => {
      sessionActivity.stop();
      reject(new Error("上传培训素材失败（网络中断）"));
    };
    request.ontimeout = () => {
      sessionActivity.stop();
      reject(new Error("上传培训素材超时，请重试。"));
    };
    request.onabort = () => {
      sessionActivity.stop();
      reject(new Error("上传培训素材已取消。"));
    };
    request.send(form);
  });
}

// --- M3 客户运营 v2（ADM-10）--------------------------------------------------

export interface CustomerLifecycleItem {
  user_id: string;
  username: string;
  display_name: string;
  created_at: string;
  last_active_at: string;
  available_credits: number;
  recharge_total_fen: number;
  succeeded_30d: number;
  failed_30d: number;
  stage: string;
  health_score: number;
}

export interface CustomerLifecycleResponse {
  items: CustomerLifecycleItem[];
  /** T30：真实总数（此前缺失，前端只能拿本页行数伪造）。 */
  total?: number;
  distribution: Array<{
    stage: string;
    count: number;
    min_score: number;
    max_score: number;
  }>;
  lifecycleRule: string;
  healthRule: string;
  /** 低于该健康分标红（运营参数，客户列表与本页共用）。 */
  healthAlertScore: number;
  lowBalanceThreshold: number;
  limit: number;
  offset: number;
}

// --- 客户运营参数（整改 T29）-----------------------------------------------------

export interface CustomerOpsParams {
  low_balance_threshold: number;
  health_alert_score: number;
  rule: string;
}

export async function getCustomerOpsParams(): Promise<CustomerOpsParams> {
  return adminRead("/api/control/customer-ops-params", "读取运营参数失败");
}

export async function updateCustomerOpsParams(input: {
  lowBalanceThreshold: number;
  healthAlertScore: number;
  reason: string;
  idempotencyKey?: string;
}): Promise<CustomerOpsParams> {
  return adminWrite(
    "/api/control/customer-ops-params",
    {
      low_balance_threshold: input.lowBalanceThreshold,
      health_alert_score: input.healthAlertScore,
    },
    input.reason,
    "保存运营参数失败",
    input.idempotencyKey,
    "PUT",
  );
}

export async function listCustomerLifecycle(
  options: { stage?: string; limit?: number; offset?: number } = {},
): Promise<CustomerLifecycleResponse> {
  const params = new URLSearchParams();
  if (options.stage) params.set("stage", options.stage);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  return adminRead(
    `/api/control/customers/lifecycle?${params.toString()}`,
    "读取客户运营数据失败",
  );
}

// --- M4 队列与 Worker 观测（ADM-11）-------------------------------------------

export interface WorkerQueueRow {
  status: string;
  count: number;
  oldest_minutes?: number;
  sort?: string;
}

export interface WorkerObservations {
  queues: {
    video: WorkerQueueRow[];
    oral: WorkerQueueRow[];
    viralRefresh: WorkerQueueRow[];
    publish: WorkerQueueRow[];
  };
  attention: {
    videoStaleMinutes: number | null;
    videoStaleThresholdMinutes: number;
    oralStaleMinutes: number | null;
    oralStaleThresholdMinutes: number;
    publishStaleMinutes: number | null;
    publishStaleThresholdMinutes: number;
    oralQuarantinedTasks: number;
    oralQuarantinedAvatars: number;
    oralQuarantinedVoices: number;
    stuckPreparations: number;
    stuckPreparationOldestMinutes: number;
  };
  rule: string;
}

export async function listWorkerObservations(): Promise<WorkerObservations> {
  return adminRead("/api/control/worker-observations", "读取队列观测失败");
}

// --- ADM-18 发布效果回流（默认关）--------------------------------------------

export interface PublishStatsItem {
  id: string;
  username: string;
  display_name: string;
  platform: string;
  title: string;
  platform_item_id: string;
  short_url: string;
  stats: {
    likes: number;
    comments: number | null;
    shares: number | null;
    collects: number | null;
  } | null;
  stats_synced_at: string;
  published_at: string;
}

export async function listPublishStats(
  options: { username?: string; limit?: number; offset?: number } = {},
): Promise<{
  enabled: boolean;
  items: PublishStatsItem[];
  total: number;
  rule: string;
  limit: number;
  offset: number;
}> {
  const params = new URLSearchParams();
  if (options.username) params.set("username", options.username);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  return adminRead(
    `/api/control/publish-stats?${params.toString()}`,
    "读取发布成效失败",
  );
}

export interface GlobalSearchItem {
  type: "customer" | "order" | "task";
  id: string;
  label: string;
  detail: string;
}

/** 顶栏全局搜索（整改 T39）：客户名、订单号、任务号。 */
export async function globalSearch(
  query: string,
): Promise<{ items: GlobalSearchItem[] }> {
  return adminRead(
    `/api/control/search?${new URLSearchParams({ q: query }).toString()}`,
    "搜索失败",
  );
}

/** 菜单显隐用：开关关闭时「发布成效」不出现在侧边栏。 */
export async function readPublishStatsEnabled(): Promise<{
  enabled: boolean;
}> {
  return adminRead(
    "/api/control/publish-stats/enabled",
    "读取发布成效开关失败",
  );
}

export async function setPublishStatsEnabled(input: {
  enabled: boolean;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ enabled: boolean }> {
  return adminWrite(
    "/api/control/publish-stats/enabled",
    { enabled: input.enabled },
    input.reason,
    "切换发布效果回流失败",
    input.idempotencyKey,
    "PUT",
  );
}

export async function syncPublishStats(input: {
  id: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string; stats: PublishStatsItem["stats"] }> {
  return adminWrite(
    `/api/control/publish-stats/${encodeURIComponent(input.id)}/sync`,
    {},
    input.reason,
    "同步发布效果失败",
    input.idempotencyKey,
  );
}

// --- ADM-23 客户队列留存 -------------------------------------------------------

export interface CustomerRetentionResponse {
  months: number;
  cohorts: Array<{
    cohort: string;
    size: number;
    activeByMonth: Record<string, number>;
  }>;
  rule: string;
}

export async function readCustomerRetention(
  months = 6,
): Promise<CustomerRetentionResponse> {
  return adminRead(
    `/api/control/customers/retention?months=${months}`,
    "读取客户留存失败",
  );
}

// --- ADM-21 工单/反馈（管理端代录）--------------------------------------------

export interface SupportTicket {
  id: string;
  target_user_id: string;
  target_username: string;
  target_display_name: string;
  category: string;
  category_label: string;
  summary: string;
  status: string;
  status_label: string;
  handler_user_id: string;
  handler_username: string;
  resolution: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  /** P0–P3，P0 最紧急；未结案工单按此排序。 */
  priority?: string;
  /** 关联对象：`task:<任务号>` 或 `order:<订单号>`，空串表示无。 */
  related_ref?: string;
}

export interface TicketHandler {
  user_id: string;
  username: string;
  display_name: string;
}

/** 可指派的工单负责人：启用中的管理员。 */
export async function listTicketHandlers(): Promise<{
  items: TicketHandler[];
}> {
  return adminRead(
    "/api/control/support-tickets/handlers",
    "读取可指派负责人失败",
  );
}

export async function listSupportTickets(
  options: {
    status?: string;
    category?: string;
    username?: string;
    /** 客户编号，精确匹配（客户详情「工单」页签用）。 */
    userId?: string;
    limit?: number;
    offset?: number;
  } = {},
): Promise<{
  items: SupportTicket[];
  total: number;
  limit: number;
  offset: number;
}> {
  const params = new URLSearchParams();
  if (options.status) params.set("status", options.status);
  if (options.category) params.set("category", options.category);
  if (options.username) params.set("username", options.username);
  if (options.userId) params.set("user_id", options.userId);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  return adminRead(
    `/api/control/support-tickets?${params.toString()}`,
    "读取工单失败",
  );
}

export async function createSupportTicket(input: {
  targetUserId: string;
  category: string;
  summary: string;
  priority?: string;
  relatedRef?: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string }> {
  return adminWrite(
    "/api/control/support-tickets",
    {
      target_user_id: input.targetUserId,
      category: input.category,
      summary: input.summary,
      priority: input.priority ?? "P2",
      related_ref: input.relatedRef ?? "",
    },
    input.reason,
    "登记工单失败",
    input.idempotencyKey,
  );
}

export async function updateSupportTicket(input: {
  id: string;
  status?: string;
  resolution?: string;
  priority?: string;
  handlerUserId?: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ id: string }> {
  return adminWrite(
    `/api/control/support-tickets/${encodeURIComponent(input.id)}`,
    {
      status: input.status ?? "",
      resolution: input.resolution ?? "",
      priority: input.priority ?? "",
      handler_user_id: input.handlerUserId ?? "",
    },
    input.reason,
    "更新工单失败",
    input.idempotencyKey,
    "PATCH",
  );
}

// --- M1 退款管理（ADM-08 最小版）--------------------------------------------
// 双事实清单：REFUND_APPROVAL 反向调账（账本侧）× 退付执行登记（资金侧）。

export interface RefundListItem {
  /** 旧服务端缺省时必须按未核对处理，不能据此登记新的退付。 */
  source_verified?: boolean;
  original_recharge_order_no?: string;
  adjustment_id: string;
  target_user_id: string;
  target_username: string;
  target_display_name: string;
  source_document_ref: string;
  reason: string;
  created_at: string;
  admin_username: string;
  credits_deducted: number;
  executed: boolean;
  channel: string;
  channel_label: string;
  provider_ref: string;
  executed_at: string;
  executed_by: string;
  note: string;
}

export interface RefundListResponse {
  items: RefundListItem[];
  total: number;
  limit: number;
  offset: number;
}

export async function listRefunds(
  options: {
    targetUsername?: string;
    executed?: "" | "pending" | "done";
    limit?: number;
    offset?: number;
  } = {},
): Promise<RefundListResponse> {
  const params = new URLSearchParams();
  if (options.targetUsername)
    params.set("target_username", options.targetUsername);
  if (options.executed) params.set("executed", options.executed);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  return adminRead<RefundListResponse>(
    `/api/control/refunds?${params.toString()}`,
    "读取退款清单失败",
  );
}

export async function markRefundExecution(input: {
  adjustmentId: string;
  channel: "wechat_manual" | "offline_transfer" | "other";
  providerRef: string;
  note?: string;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ adjustment_id: string; executed: boolean }> {
  return adminWrite(
    `/api/control/refunds/${encodeURIComponent(input.adjustmentId)}/execution`,
    {
      channel: input.channel,
      provider_ref: input.providerRef,
      note: input.note ?? "",
    },
    input.reason,
    "登记退付执行失败",
    input.idempotencyKey,
  );
}

export interface AdjustmentListOptions {
  limit?: number;
  offset?: number;
  sort?: "asc" | "desc";
}

/**
 * Fetch the adjustment history for a specific user with offset-based pagination.
 *
 * GET /api/control/customers/{user_id}/adjustments?limit=&offset=
 */
export async function listAdminAdjustments(
  userId: string,
  options: AdjustmentListOptions = {},
): Promise<AdjustmentListResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));
  if (options.sort !== undefined) params.set("sort", options.sort);

  const response = await requestControl(
    `/api/control/customers/${encodeURIComponent(userId)}/adjustments?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    let detail = "读取调账历史失败";
    try {
      const body: unknown = await response.json();
      if (typeof body === "object" && body !== null && !Array.isArray(body)) {
        const d = (body as Record<string, unknown>).detail;
        if (typeof d === "object" && d !== null) {
          const msg = (d as Record<string, unknown>).message;
          if (typeof msg === "string" && msg.trim()) {
            detail = `读取调账历史失败：${msg}（${response.status}）`;
          }
        }
      }
    } catch {
      /* non-JSON body */
    }
    throw new AdminAdjustmentError(detail, response.status);
  }

  return response.json() as Promise<AdjustmentListResponse>;
}

// ---------------------------------------------------------------------------
// T34 — Customer session API (ADM-02)
// ---------------------------------------------------------------------------

export const AdminSessionError = AdminControlError;

export interface CustomerSessionListItem {
  session_id: string;
  user_id: string;
  username: string;
  device_id: string;
  session_epoch: number;
  lease_until: string;
  last_heartbeat_at: string;
  created_at: string;
  updated_at: string;
  device_name: string;
  platform: string;
  slot_no: number;
  device_status: string;
}

export interface CustomerSessionListResponse {
  items: CustomerSessionListItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface CustomerSessionListOptions {
  status?: string;
  limit?: number;
  offset?: number;
}

/**
 * Overview of every currently live customer session (A11).
 *
 * GET /api/control/customer-sessions/live?limit=&offset=
 */
export async function listLiveSessions(
  options: { keyword?: string; limit?: number; offset?: number } = {},
): Promise<CustomerSessionListResponse> {
  const params = new URLSearchParams();
  if (options.keyword) params.set("keyword", options.keyword);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));

  const response = await requestControl(
    `/api/control/customer-sessions/live?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    throw await parseActivationError(response, "读取在线会话失败");
  }

  return response.json() as Promise<CustomerSessionListResponse>;
}

/**
 * Fetch the live customer session state (the 029 one-row-per-user model).
 *
 * GET /api/control/customers/{user_id}/sessions?status=&limit=&offset=
 */
export async function listCustomerSessions(
  userId: string,
  options: CustomerSessionListOptions = {},
): Promise<CustomerSessionListResponse> {
  const params = new URLSearchParams();
  if (options.status) params.set("status", options.status);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));

  const response = await requestControl(
    `/api/control/customers/${encodeURIComponent(userId)}/sessions?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    throw await parseActivationError(response, "读取客户会话失败");
  }

  return response.json() as Promise<CustomerSessionListResponse>;
}

export async function revokeCustomerSession(
  sessionId: string,
  sessionEpoch: number,
  reason: string,
  idempotencyKey: string,
): Promise<{ request_id: string }> {
  return adminWrite<{ request_id: string }>(
    `/api/control/customer-sessions/${encodeURIComponent(sessionId)}/revoke`,
    { session_epoch: sessionEpoch },
    reason,
    "结束会话失败",
    idempotencyKey,
  );
}

// ---------------------------------------------------------------------------
// T34 — Audit log API (ADM-02)
// ---------------------------------------------------------------------------

export const AdminAuditError = AdminControlError;

export interface AuditTariffSnapshot {
  enabled?: boolean;
  unit_credits?: string | null;
  unit_cost_fen?: string | null;
  unit_rounding?: string | null;
  version?: number;
}

export interface AuditLogItem {
  event_id: string;
  event_type: string;
  actor_user_id: string;
  actor_username: string;
  target_user_id: string;
  target_username?: string;
  source_document_type: string;
  source_document_ref: string;
  reason: string;
  request_id: string;
  created_at: string;
  change_subject?: string | null;
  old_unit_price_fen?: number | null;
  new_unit_price_fen?: number | null;
  /** 服务端派生的费率快照或采集设置变更（不含密钥）。 */
  change_detail?: {
    old?: AuditTariffSnapshot | null;
    new?: AuditTariffSnapshot | null;
    changes?: Record<string, { before: unknown; after: unknown }> | null;
  } | null;
  /** 方案 P1：高敏事件（退款扣减、密钥明文、数据导出等），列表整行标红。 */
  sensitive?: boolean;
  event_label?: string;
  event_group?: string;
  event_group_label?: string;
  target_label?: string;
  target_company_name?: string;
  change_summary?: string;
}

export interface AuditLogResponse {
  items: AuditLogItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface AuditLogOptions {
  scope?: "admin" | "customer" | "all";
  eventType?: string;
  /** 方案 P1：分组筛选，逗号分隔多组（funds,login）；服务端映射成事件集合。 */
  eventGroup?: string;
  actorUserId?: string;
  targetUserId?: string;
  actorUsername?: string;
  targetUsername?: string;
  createdFrom?: string;
  createdTo?: string;
  limit?: number;
  offset?: number;
}

/**
 * Fetch the unified audit trail (A10: five audited surfaces UNIONed) with
 * pagination and combined filters.
 *
 * GET /api/control/audit-log?scope=&event_type=&actor_user_id=&target_user_id=
 *   &created_from=&created_to=&limit=&offset=
 *
 * P0-3：`scope` 默认 admin——客户工作台的日常动作也写在同一张表，整表并入
 * 会淹没管理员操作；客户详情的「操作记录」用 scope=customer + targetUserId
 * 查看某位客户自己的动作。
 */
export async function getGenerationRecordHistory(
  recordType: string,
  recordId: string,
  offset = 0,
): Promise<{
  items: { id: string; before: string | null; after: string; at: string }[];
  total: number;
  limit: number;
  offset: number;
  measurementStartedAt: string;
  historyRule: string;
}> {
  const response = await requestControl(
    `/api/control/generation-records/${encodeURIComponent(recordType)}/${encodeURIComponent(recordId)}/history?limit=20&offset=${offset}`,
    { method: "GET" },
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取状态历史失败");
  return response.json();
}

export async function listAuditLog(
  options: AuditLogOptions = {},
): Promise<AuditLogResponse> {
  const params = new URLSearchParams();
  if (options.scope) params.set("scope", options.scope);
  if (options.eventType) params.set("event_type", options.eventType);
  if (options.eventGroup) params.set("event_group", options.eventGroup);
  if (options.actorUserId) params.set("actor_user_id", options.actorUserId);
  if (options.targetUserId) params.set("target_user_id", options.targetUserId);
  if (options.actorUsername)
    params.set("actor_username", options.actorUsername);
  if (options.targetUsername)
    params.set("target_username", options.targetUsername);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined)
    params.set("offset", String(options.offset));

  const response = await requestControl(
    `/api/control/audit-log?${params.toString()}`,
    { method: "GET" },
  );

  if (!response.ok) {
    throw await parseActivationError(response, "读取审计日志失败");
  }

  return response.json() as Promise<AuditLogResponse>;
}

/** 审计导出（方案 P1）：与列表同筛选口径的 audit-log.csv。 */
export async function downloadAuditLogCsv(
  options: AuditLogOptions = {},
): Promise<void> {
  const params = new URLSearchParams();
  if (options.scope) params.set("scope", options.scope);
  if (options.eventType) params.set("event_type", options.eventType);
  if (options.eventGroup) params.set("event_group", options.eventGroup);
  if (options.actorUsername)
    params.set("actor_username", options.actorUsername);
  if (options.targetUsername)
    params.set("target_username", options.targetUsername);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  const suffix = params.toString() ? `?${params.toString()}` : "";
  const response = await requestControl(`/api/control/audit-log.csv${suffix}`, {
    method: "GET",
  });
  if (!response.ok) {
    throw new Error(`下载审计导出失败（${response.status}）`);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "audit-log.csv";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------------------------------------------------------------------------
// Generation records — paid media and AI-operation traceability
// ---------------------------------------------------------------------------

export type AdminGenerationRecord =
  components["schemas"]["ControlGenerationRecord"] & {
    short_ref?: string | null;
    root_task_id?: string | null;
    retry_path?: "ARCHIVE_ONLY" | "PRE_PROVIDER" | null;
    handling_advice?: string | null;
  };
export type AdminGenerationRecordPage =
  components["schemas"]["ControlGenerationRecordPage"];
export type AdminGenerationRecordSummary =
  components["schemas"]["ControlGenerationRecordSummary"];
/** 方案 P1 聚合卡字段：服务端已返回，OpenAPI 类型待整体重生成前先本地补齐
 * （与失败率报告同一处理方式）。 */
export type AdminGenerationRecordSummaryCards = AdminGenerationRecordSummary & {
  succeeded_count?: number;
  failed_count?: number;
  success_rate_pct?: number | null;
  avg_duration_seconds?: number | null;
};

export async function getAdminGenerationRecords(
  options: {
    limit?: number;
    offset?: number;
    username?: string;
    projectName?: string;
    userId?: string;
    status?: string;
    recordType?: string;
    failurePhase?: string;
    diagnostics?: boolean;
    failureCategory?: string;
    taskRef?: string;
    createdFrom?: string;
    createdTo?: string;
  } = {},
): Promise<AdminGenerationRecordPage> {
  const params = new URLSearchParams({
    limit: String(options.limit ?? 50),
    offset: String(options.offset ?? 0),
  });
  if (options.userId) params.set("user_id", options.userId);
  if (options.username) params.set("username", options.username);
  if (options.projectName) params.set("project_name", options.projectName);
  if (options.status) params.set("status", options.status);
  if (options.recordType) params.set("record_type", options.recordType);
  if (options.diagnostics) params.set("diagnostics", "true");
  if (options.failureCategory)
    params.set("failure_category", options.failureCategory);
  if (options.failurePhase) params.set("failure_phase", options.failurePhase);
  // P0-9 检索：服务端 task_ref 口径按任务编号匹配。
  if (options.taskRef) params.set("task_ref", options.taskRef);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  const response = await requestControl(
    `/api/control/generation-records?${params.toString()}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取生成记录失败");
  }
  return response.json() as Promise<AdminGenerationRecordPage>;
}

export async function getAdminGenerationRecordSummary(
  options: {
    username?: string;
    projectName?: string;
    userId?: string;
    status?: string;
    recordType?: string;
    failurePhase?: string;
    taskRef?: string;
    createdFrom?: string;
    createdTo?: string;
  } = {},
): Promise<AdminGenerationRecordSummaryCards> {
  const params = new URLSearchParams();
  if (options.userId) params.set("user_id", options.userId);
  if (options.username) params.set("username", options.username);
  if (options.projectName) params.set("project_name", options.projectName);
  if (options.status) params.set("status", options.status);
  if (options.recordType) params.set("record_type", options.recordType);
  if (options.failurePhase) params.set("failure_phase", options.failurePhase);
  // task_ref 与列表同发，聚合口径跟随筛选。
  if (options.taskRef) params.set("task_ref", options.taskRef);
  if (options.createdFrom) params.set("created_from", options.createdFrom);
  if (options.createdTo) params.set("created_to", options.createdTo);
  const query = params.toString();
  const response = await requestControl(
    `/api/control/generation-records/summary${query ? `?${query}` : ""}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取生成记录聚合失败");
  }
  return response.json() as Promise<AdminGenerationRecordSummaryCards>;
}

/** 告警总览单条（方案 P2）：四类告警（失败率/成本未配置/对账异常/高敏审计）。 */
export type AdminAlertOverviewItem = {
  key: string;
  severity: "danger" | "warn";
  headline: string;
  detail: string;
  count: number;
};

export type AdminAlertsOverview = {
  items: AdminAlertOverviewItem[];
  recipient_display_name: string | null;
  generated_at: string;
};

export async function getAlertsOverview(): Promise<AdminAlertsOverview> {
  const response = await requestControl("/api/control/alerts/overview", {
    method: "GET",
  });
  if (!response.ok) {
    throw await parseActivationError(response, "读取告警总览失败");
  }
  return response.json() as Promise<AdminAlertsOverview>;
}

// ---------------------------------------------------------------------------
// 失败率告警（方案 P1-5）—— GET /api/control/alerts/failure-rate
// ---------------------------------------------------------------------------

export type AdminFailureRateError =
  components["schemas"]["FailureRateError"] & {
    total?: number;
    failure_rate_percent?: number;
    threshold_percent?: number;
    min_sample_size?: number;
    exceeded?: boolean;
  };
export type AdminFailureRateGroup = Omit<
  components["schemas"]["FailureRateGroup"],
  "top_errors"
> & {
  threshold_percent?: number;
  min_sample_size?: number;
  top_errors: AdminFailureRateError[];
};
// 生成类型落后于服务端：报告已带上告警接收人（P2-4），这里按服务端契约补齐，
// 等下一次整体重生成 OpenAPI 类型后可删掉交叉部分。
export type AdminFailureRateReport = Omit<
  components["schemas"]["FailureRateReport"],
  "groups"
> & {
  groups: AdminFailureRateGroup[];
  recipient_user_id?: string | null;
  recipient_display_name?: string | null;
};

/**
 * 近 1 小时失败率报告（「通知与告警」页）。只读端点（AdminReader），
 * 不走写契约；`alerting` 为真表示已有类型越过阈值且样本量达标。
 */
export async function getFailureRateAlerts(): Promise<AdminFailureRateReport> {
  return adminRead<AdminFailureRateReport>(
    "/api/control/alerts/failure-rate",
    "读取失败率告警失败",
  );
}

// ---------------------------------------------------------------------------
// 通知与告警设置（方案 P2-4）—— /api/control/settings/alerts
// ---------------------------------------------------------------------------

/**
 * 告警设置快照：接收人（可空）+ 失败率口径。手写而非取自生成类型——
 * 与客户标注同理，避免为一个端点重生成整份 OpenAPI 类型。
 */
export interface AlertNotificationPolicy {
  key:
    | "failure_rate"
    | "unconfigured_rates"
    | "reconciliation"
    | "sensitive_events"
    | "collection_budget";
  enabled: boolean;
  threshold_count: number;
  window_minutes: number;
  channel: "email" | null;
  recipient_user_id: string | null;
}
export interface AlertFailureRule {
  record_type: string;
  error_code: string | null;
  threshold_percent: number;
  min_sample_size: number;
}
export interface AlertSettings {
  recipient_user_id: string | null;
  recipient_display_name: string | null;
  failure_rate_window_minutes: number;
  failure_rate_threshold_percent: number;
  failure_rate_min_sample: number;
  notification_policies?: AlertNotificationPolicy[];
  failure_rules?: AlertFailureRule[];
  updated_by_user_id: string | null;
  updated_at: string | null;
}

export type AlertSettingsFields = Pick<
  AlertSettings,
  | "recipient_user_id"
  | "failure_rate_window_minutes"
  | "failure_rate_threshold_percent"
  | "failure_rate_min_sample"
  | "notification_policies"
  | "failure_rules"
>;

export interface AlertRecipientCandidate {
  user_id: string;
  username: string;
  display_name: string;
  role: string;
}

export function getAlertSettings(): Promise<AlertSettings> {
  return adminRead<AlertSettings>(
    "/api/control/settings/alerts",
    "读取告警设置失败",
  );
}

/** 可作接收人的账号：启用中的管理员与审计员（读侧，普通管理员可见）。 */
export function listAlertRecipientCandidates(): Promise<{
  items: AlertRecipientCandidate[];
}> {
  return adminRead<{ items: AlertRecipientCandidate[] }>(
    "/api/control/settings/alerts/recipient-candidates",
    "读取告警接收人候选失败",
  );
}

/**
 * 全量更新告警设置（写契约：confirm + reason + 幂等键，旧值 / 新值入审计）。
 * `recipient_user_id` 为 null 表示显式「不指定接收人」。
 */
export function updateAlertSettings(
  fields: AlertSettingsFields,
  reason: string,
  idempotencyKey?: string,
): Promise<AlertSettings> {
  return adminWrite<AlertSettings>(
    "/api/control/settings/alerts",
    fields,
    reason,
    "保存告警设置失败",
    idempotencyKey,
    "PUT",
  );
}

// ---------------------------------------------------------------------------
// 注册赠送积分 —— /api/control/settings/registration-bonus
// ---------------------------------------------------------------------------

/**
 * 注册赠送积分设置快照：新注册主账号一次性获得的积分数（0 = 关闭）。
 * 手写而非取自生成类型——与告警设置同理，避免为一个端点重生成整份
 * OpenAPI 类型。
 */
export interface RegistrationBonusSettings {
  bonus_credits: number;
  updated_by_user_id: string | null;
  updated_by_display_name: string | null;
  updated_at: string | null;
}

export type RegistrationBonusFields = Pick<
  RegistrationBonusSettings,
  "bonus_credits"
>;

export function getRegistrationBonusSettings(): Promise<RegistrationBonusSettings> {
  return adminRead<RegistrationBonusSettings>(
    "/api/control/settings/registration-bonus",
    "读取注册赠送设置失败",
  );
}

/**
 * 全量更新注册赠送积分（写契约：confirm + reason + 幂等键，旧值 / 新值
 * 入审计）。只影响此后新注册的主账号，不补发存量。
 */
export function updateRegistrationBonusSettings(
  fields: RegistrationBonusFields,
  reason: string,
  idempotencyKey?: string,
): Promise<RegistrationBonusSettings> {
  return adminWrite<RegistrationBonusSettings>(
    "/api/control/settings/registration-bonus",
    fields,
    reason,
    "保存注册赠送设置失败",
    idempotencyKey,
    "PUT",
  );
}

// ---------------------------------------------------------------------------
// 团队与权限（方案 P2-4）—— /api/control/team，全部为超级管理员专属
// ---------------------------------------------------------------------------

export type TeamRole = "admin" | "auditor";

export interface TeamMember {
  user_id: string;
  username: string;
  display_name: string;
  role: string;
  is_active: boolean;
  is_super_admin: boolean;
  has_password: boolean;
  /** 空串 = 从未登录。 */
  last_login_at: string;
  created_at: string;
  /** 生效的角色模板（审计员 / 超管由角色与标记决定）与其中文名（整改 T41）。 */
  template?: string;
  template_label?: string;
  /** 库里存的原值：null = 沿用旧语义（普通管理员即运营）。 */
  assigned_template?: string | null;
}

/** 可分配给管理员的角色模板；超管由标记决定、审计员由角色决定。 */
export type AssignableTemplate = "operations" | "finance" | "content";

export interface TeamMemberCreateFields {
  username: string;
  display_name: string;
  role: TeamRole;
  password: string;
  template?: AssignableTemplate;
}

export interface TeamMemberUpdateFields {
  display_name?: string;
  is_active?: boolean;
  is_super_admin?: boolean;
  template?: AssignableTemplate;
}

export function listTeamMembers(): Promise<{ items: TeamMember[] }> {
  return adminRead<{ items: TeamMember[] }>(
    "/api/control/team/members",
    "读取团队成员失败",
  );
}

export function createTeamMember(
  fields: TeamMemberCreateFields,
  reason: string,
  idempotencyKey?: string,
): Promise<TeamMember> {
  return adminWrite<TeamMember>(
    "/api/control/team/members",
    { ...fields },
    reason,
    "新增团队成员失败",
    idempotencyKey,
  );
}

/**
 * 更新成员：显示名 / 启用状态 / 超管标记，至少带一项。停用会同时吊销该成员
 * 的全部管理会话；不能停用自己、不能动自己的超管标记、不能移除最后一个超管
 * （服务端 400，界面直接展示其中文说明）。
 */
export function updateTeamMember(
  userId: string,
  fields: TeamMemberUpdateFields,
  reason: string,
  idempotencyKey?: string,
): Promise<TeamMember> {
  return adminWrite<TeamMember>(
    `/api/control/team/members/${encodeURIComponent(userId)}`,
    { ...fields },
    reason,
    "更新团队成员失败",
    idempotencyKey,
    "PATCH",
  );
}

/** 超管为成员设置新密码；旧密码立即失效，该成员全部管理会话被吊销。 */
export function resetTeamMemberPassword(
  userId: string,
  password: string,
  reason: string,
  idempotencyKey?: string,
): Promise<{ user_id: string; revoked_sessions: number; request_id: string }> {
  return adminWrite<{
    user_id: string;
    revoked_sessions: number;
    request_id: string;
  }>(
    `/api/control/team/members/${encodeURIComponent(userId)}/password`,
    { password },
    reason,
    "重置成员密码失败",
    idempotencyKey,
  );
}

export type AdminExternalCall = components["schemas"]["ExternalCallSummary"] & {
  task_id?: string | null;
  request_id?: string | null;
  exception_type?: string | null;
  failure_category?: string | null;
  /** T36/T37：责任侧（platform/our_service/config/user_content），后端归类器给出。 */
  failure_owner?: string | null;
  advice?: string | null;
  mapping_revision?: string | null;
  mapping_evidence?: string | null;
};
export type AdminExternalCallList = components["schemas"]["ExternalCallList"];
export type AdminExternalCallResponse =
  components["schemas"]["ExternalCallResponse"];

export type GlobalExternalCallPage = Omit<
  components["schemas"]["GlobalExternalCallPage"],
  "items"
> & {
  items: Array<{
    call: AdminExternalCall;
    task_type: string | null;
    task_id: string | null;
    request_id: string | null;
  }>;
};
export type GlobalExternalCallFilters = {
  provider?: string;
  endpoint?: string;
  outcome?: string;
  task_ref?: string;
  created_from?: string;
  created_to?: string;
  offset?: number;
  limit?: number;
};

export async function listGlobalExternalCalls(
  filters: GlobalExternalCallFilters,
): Promise<GlobalExternalCallPage> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== "") query.set(key, String(value));
  }
  const response = await requestControl(
    `/api/control/external-calls?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取接口调用日志失败");
  return response.json();
}

/**
 * P0-9：某条生成记录的全部第三方接口调用，按时间顺序。
 *
 * GET /api/control/generation-records/{record_type}/{record_id}/calls —
 * 把「这条记录到底出网调了几次、供应商怎么回」摊开给运营看，
 * 与记录级三字段（provider_error_code / provider_message / advice）互补。
 */
export async function getAdminGenerationRecordCalls(
  recordType: string,
  recordId: string,
  page?: { limit: number; offset: number },
): Promise<AdminExternalCallList> {
  const query = page
    ? `?limit=${encodeURIComponent(page.limit)}&offset=${encodeURIComponent(page.offset)}`
    : "";
  const response = await requestControl(
    `/api/control/generation-records/${encodeURIComponent(recordType)}/${encodeURIComponent(recordId)}/calls${query}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取第三方调用记录失败");
  }
  return response.json() as Promise<AdminExternalCallList>;
}

/** 生成结果的派生缩略图（方案 P2-1）；没有可签的图时 `url` 为 null。 */
export type AdminGenerationRecordThumbnail =
  components["schemas"]["GenerationRecordThumbnail"];

/**
 * 签发某条生成记录的缩略图地址。
 *
 * 服务端只签入库时派生的小图，并在签出成功时写一条审计——所以调用方应当按需取
 * （例如详情展开时），而不是在列表渲染时批量拉。
 */
export async function getAdminGenerationRecordThumbnail(
  recordType: string,
  recordId: string,
): Promise<AdminGenerationRecordThumbnail> {
  const response = await requestControl(
    `/api/control/generation-records/${encodeURIComponent(recordType)}/${encodeURIComponent(recordId)}/thumbnail`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取生成结果缩略图失败");
  }
  return response.json() as Promise<AdminGenerationRecordThumbnail>;
}

/**
 * P0-9：读取一次调用的原始响应（已脱敏）。
 *
 * GET /api/control/external-calls/{call_id}/response — 每次查看都写高敏
 * 审计（external_call.response_view），因此不做缓存、不自动调用，只在
 * 运营显式点击时读取；审计员角色被服务端 403 拦截，界面据此隐藏入口。
 */
export async function getExternalCallResponse(
  callId: string,
): Promise<AdminExternalCallResponse> {
  const response = await requestControl(
    `/api/control/external-calls/${encodeURIComponent(callId)}/response`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取调用原始响应失败");
  }
  return response.json() as Promise<AdminExternalCallResponse>;
}

export interface FirstFrameReconcileResult {
  task_id: string;
  result: "RESUMED" | "FAILED";
  detail_code: string | null;
}

/**
 * Reconcile a first-frame task stuck in SUBMISSION_UNCERTAIN.
 *
 * `POST /api/control/first-frame-tasks/{task_id}/reconcile` — the operator
 * entry for a task whose provider submission outcome is unknown. The server
 * asks the provider what really happened (never a second paid submission)
 * and answers RESUMED (requeued, status back to PENDING) or FAILED.
 *
 * The route consumes no body: its OpenAPI operation declares
 * `requestBody?: never`, it does not run the write contract, and a repeat
 * answers 409 `IMAGE_TASK_NOT_UNCERTAIN` rather than replaying — so there is
 * nothing for an idempotency key to do. It is still sent through `adminWrite`
 * because a POST on this lane is CSRF-gated: a bare `requestControl` POST
 * carries no CSRF header and the server answers 403 `ADMIN_CSRF_REQUIRED`.
 * The reason travels for shape consistency with every other admin write; the
 * server derives the audit wording from the reconcile decision instead.
 */
export async function reconcileFirstFrameTask(
  taskId: string,
  reason: string,
): Promise<FirstFrameReconcileResult> {
  return adminWrite<FirstFrameReconcileResult>(
    `/api/control/first-frame-tasks/${encodeURIComponent(taskId)}/reconcile`,
    {},
    reason,
    "首帧任务对账失败",
  );
}

export interface GenerationRetryResult {
  task_id: string;
  status: string;
  archive_status: string;
}

/**
 * 一键重试一条视频生成记录（方案 P1-4）。
 *
 * `POST /api/control/generation-records/{record_id}/retry` —— 能否原地重试
 * 由服务端按既有业务规则裁决（任务状态 + 错误码），拒绝时返回具体原因，
 * 前端不复制这套判断。reason 同时作为业务层 retry_reason 留痕。
 *
 * 幂等键由调用方传入并在「请求可能已提交但响应丢了」的失败后沿用同一个：
 * 每次都自动换新键，第二次确认服务端就认不出这是同一次操作，任务已经变成
 * PENDING 之后只会被回一句「不可重试」。不传时才自动生成。
 */
export function retryGenerationRecord(
  recordId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<GenerationRetryResult> {
  return adminWrite<GenerationRetryResult>(
    `/api/control/generation-records/${encodeURIComponent(recordId)}/retry`,
    {},
    reason,
    "重试生成任务失败",
    idempotencyKey,
  );
}

/**
 * 「查看成片 / 查看图片」：读取生成记录的原件（方案 P2-2）。
 *
 * `GET /api/control/generation-records/{record_type}/{record_id}/content` ——
 * 客户生成内容是高敏数据，服务端每次查看都写
 * `generation_record.content_view` 审计（与 external_call.response_view 同一
 * 口径），所以只在运营显式点击时调用，不做预取、不做缓存。返回 Blob，由
 * 调用方转 object URL 喂给 `<video>` / `<img>`（视频可拖动进度：服务端支持
 * Range，整段拿到本地后由浏览器自行 seek）。
 */
export async function getGenerationRecordContent(
  recordType: string,
  recordId: string,
): Promise<Blob> {
  const response = await requestControl(
    `/api/control/generation-records/${encodeURIComponent(recordType)}/${encodeURIComponent(recordId)}/content`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "读取生成记录内容失败");
  }
  return response.blob();
}

export type AdminAnalysisDiagnosticAttempt =
  components["schemas"]["AnalysisDiagnosticAttempt"];
export type AdminAnalysisDiagnosticRecord =
  components["schemas"]["AnalysisDiagnosticRecord"];
export type AdminAnalysisDiagnostics =
  components["schemas"]["AnalysisDiagnosticsResponse"];

/** P1-8 失败诊断：按任务编号或问题编号取单个拆解任务的重试历史。 */
export async function getAdminAnalysisDiagnostics(
  options: { taskId?: string; requestId?: string } = {},
): Promise<AdminAnalysisDiagnostics> {
  const params = new URLSearchParams();
  if (options.taskId) params.set("task_id", options.taskId);
  if (options.requestId) params.set("request_id", options.requestId);
  const query = params.toString();
  const response = await requestControl(
    `/api/control/analysis-diagnostics${query ? `?${query}` : ""}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw await parseActivationError(response, "查询任务诊断失败");
  }
  return response.json() as Promise<AdminAnalysisDiagnostics>;
}

// ---------------------------------------------------------------------------
// T23 — Admin adjustment write (ADM-02)
// ---------------------------------------------------------------------------

export interface AdjustmentWriteInput {
  sourceDocumentType: string;
  sourceDocumentRef: string;
  /** 负数调账绑定的原已付款充值订单号，不是审批单号。 */
  originalRechargeOrderNo?: string;
  credits: number;
  /** 同一业务操作跨重试、刷新和操作员保持不变。 */
  operationId?: string;
}

export interface AdjustmentRefundFunding {
  original_recharge_order_id: string;
  original_recharge_order_no: string;
  credit_lot_id: string;
  credits: number;
  source_credits?: number;
  /** 原充值实付金额依据，不是本次实际退付金额。 */
  source_amount_fen?: string;
  lot_remaining_before: number;
  lot_remaining_after: number;
}

export interface AdjustmentWriteResult {
  adjustment_id: string;
  order_id: string;
  credits: string;
  amount_fen: string;
  pricing_scope: string;
  wallet_balance_after: number;
  source_document_type: string;
  source_document_ref: string;
  original_recharge_order_no?: string | null;
  refund_funding?: AdjustmentRefundFunding;
  request_id: string;
}

/**
 * Create an admin adjustment: PAID order + CHARGE + wallet + audit row.
 * The write contract (confirm + reason + idempotency key) rides the shared
 * adminWrite path, and the key is preserved across ambiguous retries.
 *
 * 正数：POST /api/control/customers/{user_id}/adjustments
 * 负数：POST /api/control/customers/{user_id}/source-refunds
 */
export async function createCustomerAdjustment(
  userId: string,
  input: AdjustmentWriteInput,
  reason: string,
  idempotencyKey?: string,
): Promise<AdjustmentWriteResult> {
  // 新端点在旧服务端上只会 404；不能回退到可能忽略原充值字段的旧扣减接口。
  const isRefund = input.credits < 0;
  const endpoint = isRefund ? "source-refunds" : "adjustments";
  const result = await adminWrite<AdjustmentWriteResult>(
    `/api/control/customers/${encodeURIComponent(userId)}/${endpoint}`,
    {
      source_document_type: input.sourceDocumentType,
      source_document_ref: input.sourceDocumentRef,
      credits: input.credits,
      ...(input.originalRechargeOrderNo !== undefined
        ? { original_recharge_order_no: input.originalRechargeOrderNo }
        : {}),
      ...(input.operationId ? { operation_id: input.operationId } : {}),
    },
    reason,
    "创建后台调账失败",
    idempotencyKey,
  );
  if (isRefund) {
    const originalOrderNo = input.originalRechargeOrderNo?.trim();
    const funding: unknown = result?.refund_funding;
    // HTTP 成功不能代替来源扣减证明；缺失或不一致时保留原请求供核对和重试。
    if (
      !originalOrderNo ||
      result?.original_recharge_order_no !== originalOrderNo ||
      !isRecord(funding) ||
      funding.original_recharge_order_no !== originalOrderNo ||
      typeof funding.original_recharge_order_id !== "string" ||
      !funding.original_recharge_order_id.trim() ||
      typeof funding.credit_lot_id !== "string" ||
      !funding.credit_lot_id.trim() ||
      !Number.isSafeInteger(funding.credits) ||
      funding.credits !== -input.credits ||
      typeof funding.lot_remaining_before !== "number" ||
      !Number.isSafeInteger(funding.lot_remaining_before) ||
      funding.lot_remaining_before < 0 ||
      typeof funding.lot_remaining_after !== "number" ||
      !Number.isSafeInteger(funding.lot_remaining_after) ||
      funding.lot_remaining_after < 0 ||
      funding.lot_remaining_before - funding.lot_remaining_after !==
        funding.credits
    ) {
      throw new AdminActivationError(
        "退款扣减结果未确认：原充值扣减证明缺失或不一致，请核对积分流水并交人工核对。",
        undefined,
        "REFUND_RESPONSE_UNVERIFIED",
      );
    }
  }
  return result;
}

// ---------------------------------------------------------------------------
// 客户权益：代客开通套餐（线下已付款）与手工折扣
// ---------------------------------------------------------------------------

export interface PackageGrantInput {
  packageId: string;
  /** 操作员确认时看到的套餐版本；服务端版本不同即 409，避免按改过的套餐开通。 */
  packageVersion: number;
  /** 线下收款凭证号（转账流水号等）。 */
  sourceDocumentRef: string;
}

export interface PackageGrantResult {
  adjustment_id: string;
  order_id: string;
  package_id: string;
  package_name: string;
  amount_fen: number;
  credits: number;
  /** 无权益套餐为 null。 */
  discount_id: string | null;
  discount_rate: string | null;
  discount_interfaces: string[];
  pricing_scope: string;
  wallet_balance_after: number;
  source_document_type: string;
  source_document_ref: string;
  request_id: string;
}

/** POST /api/control/customers/{user_id}/package-grants */
export function grantCustomerPackage(
  userId: string,
  input: PackageGrantInput,
  reason: string,
  idempotencyKey?: string,
): Promise<PackageGrantResult> {
  return adminWrite<PackageGrantResult>(
    `/api/control/customers/${encodeURIComponent(userId)}/package-grants`,
    {
      package_id: input.packageId,
      package_version: input.packageVersion,
      source_document_ref: input.sourceDocumentRef,
    },
    reason,
    "开通套餐失败",
    idempotencyKey,
  );
}

export interface CustomerDiscount {
  id: string;
  /** 4 位小数字符串，如 "0.9000"。 */
  discount_rate: string;
  /** 空数组 = 全部消耗。 */
  applicable_interfaces: string[];
  priority: number;
  is_active: boolean;
  state?: "effective" | "pending" | "expired" | "disabled";
  valid_from: string;
  valid_until: string | null;
  source: "manual" | "recharge_package";
  source_recharge_order_id: string | null;
  package_name: string | null;
  created_at: string;
}

/** GET /api/control/customers/{user_id}/discounts（生效在前、新建在前）。 */
export async function listCustomerDiscounts(
  userId: string,
): Promise<CustomerDiscount[]> {
  const body = await adminRead<{ items: CustomerDiscount[] }>(
    `/api/control/customers/${encodeURIComponent(userId)}/discounts`,
    "读取客户折扣失败",
  );
  return body.items;
}

export interface ManualDiscountInput {
  discountRate: string;
  applicableInterfaces: string[];
  /** ISO 时间；null = 永久有效。 */
  validUntil: string | null;
}

/** POST /api/control/customers/{user_id}/discounts（替换该客户当前的专项折扣）。 */
export function createCustomerDiscount(
  userId: string,
  input: ManualDiscountInput,
  reason: string,
  idempotencyKey?: string,
): Promise<{
  discount: CustomerDiscount;
  replaced_discount_ids: string[];
  request_id: string;
}> {
  return adminWrite(
    `/api/control/customers/${encodeURIComponent(userId)}/discounts`,
    {
      discount_rate: input.discountRate,
      applicable_interfaces: input.applicableInterfaces,
      valid_until: input.validUntil,
    },
    reason,
    "设置专项折扣失败",
    idempotencyKey,
  );
}

/** POST /api/control/customers/{user_id}/discounts/{discount_id}/deactivate */
export function deactivateCustomerDiscount(
  userId: string,
  discountId: string,
  reason: string,
  idempotencyKey?: string,
): Promise<{ discount_id: string; was_active: boolean; request_id: string }> {
  return adminWrite(
    `/api/control/customers/${encodeURIComponent(userId)}/discounts/${encodeURIComponent(discountId)}/deactivate`,
    {},
    reason,
    "停用专项折扣失败",
    idempotencyKey,
  );
}

// ---------------------------------------------------------------------------
// Queue-mode switch (M4/M5 review M2 follow-up, PR #68 Codex P1): the
// production control-plane read/write for the fair-queue rollout switch.
// ---------------------------------------------------------------------------

export async function fetchQueueMode(): Promise<boolean> {
  const response = await requestControl("/api/control/settings/queue-mode", {
    method: "GET",
  });
  if (!response.ok) {
    throw await parseActivationError(response, "读取队列模式失败");
  }
  const payload = (await response.json()) as { fair_queue_enabled: boolean };
  return payload.fair_queue_enabled;
}

export async function updateQueueMode(
  enabled: boolean,
  reason: string,
  idempotencyKey?: string,
): Promise<boolean> {
  const payload = await adminWrite<{ fair_queue_enabled: boolean }>(
    "/api/control/settings/queue-mode",
    { fair_queue_enabled: enabled },
    reason,
    "切换队列模式失败",
    idempotencyKey,
    "PATCH",
  );
  return payload.fair_queue_enabled;
}

export type ViralRuntimeControls = {
  collection_enabled: boolean;
  import_enabled: boolean;
  pending_imports: number;
  running_imports: number;
  failed_imports: number;
  pending_refreshes: number;
  running_refreshes: number;
  failed_refreshes: number;
  source_configured: boolean;
  keywords?: Array<{
    platform: "douyin" | "wechat_channels";
    category: string;
    keyword: string;
    enabled?: boolean;
    limit?: number | null;
  }>;
  per_keyword_limit?: number;
  next_collection_at?: string | null;
  collection_interval_days?: number;
  collection_time?: string | null;
  last_collection_at?: string | null;
  /** 采集质量规则与月度预算（方案 P1 采集设置）。 */
  quality_min_likes?: number | null;
  quality_duration_min_ms?: number | null;
  quality_duration_max_ms?: number | null;
  quality_exclude_words?: string[];
  monthly_budget_fen?: number | null;
  homepage_capacity?: number | null;
  month_spend_fen?: number;
  month_unknown_cost_count?: number;
  month_pending_cost_count?: number;
  month_total_cost_fen?: number | null;
  budget_status?: "unlimited" | "normal" | "warning" | "exhausted";
  budget_usage_percent?: number | null;
  budget_period_start?: string | null;
  budget_period_end?: string | null;
  budget_scope?: string;
  platforms: Array<{
    platform: "douyin" | "wechat_channels";
    cached_videos: number;
    last_fetched_at: string | null;
    refresh_status:
      | "not_configured"
      | "configured_only"
      | "refreshing"
      | "ok"
      | "error";
    last_refresh_error: string | null;
  }>;
};

export async function fetchViralRuntimeControls(): Promise<ViralRuntimeControls> {
  const response = await requestControl("/api/control/settings/viral", {
    method: "GET",
  });
  if (!response.ok) {
    throw await parseActivationError(response, "读取爆款视频运行状态失败");
  }
  return (await response.json()) as ViralRuntimeControls;
}

export async function updateViralRuntimeControls(
  controls: Pick<
    ViralRuntimeControls,
    | "collection_enabled"
    | "import_enabled"
    | "keywords"
    | "per_keyword_limit"
    | "collection_interval_days"
    | "collection_time"
    | "quality_min_likes"
    | "quality_duration_min_ms"
    | "quality_duration_max_ms"
    | "quality_exclude_words"
    | "monthly_budget_fen"
    | "homepage_capacity"
  > & { expected_keywords?: ViralRuntimeControls["keywords"] },
  reason: string,
  idempotencyKey?: string,
): Promise<ViralRuntimeControls> {
  return adminWrite<ViralRuntimeControls>(
    "/api/control/settings/viral",
    controls,
    reason,
    "更新爆款视频运行开关失败",
    idempotencyKey,
    "PATCH",
  );
}

export type ViralCollectionEstimate = {
  enabledKeywords: number;
  searchCallsMin: number;
  searchCallsMax: number;
  searchCostMinFen: number | null;
  searchCostMaxFen: number | null;
  videoLimit: number;
  detailCallsMin?: number;
  detailCallsMax?: number;
  physicalDataCallsMin?: number;
  physicalDataCallsMax?: number | null;
  normalRetryPhysicalCallsMax?: number;
  dataCostMinFen?: number | null;
  dataCostMaxFen?: number | null;
  normalRetryDataCostMaxFen?: number | null;
  mediaDownloadsMin?: number;
  mediaDownloadsMax?: number;
  coverDownloadsMin?: number;
  coverDownloadsMax?: number;
  storageCostFen?: null;
  transferCostFen?: null;
  cacheHits?: null;
  customerCount?: number;
  customerCreditsPerConfirmedCall?: number;
  customerCreditsMaxEach?: number | null;
  normalRetryCustomerCreditsMaxEach?: number;
  snapshot?: string;
  budget?: Pick<
    ViralRuntimeControls,
    | "month_spend_fen"
    | "month_unknown_cost_count"
    | "month_pending_cost_count"
    | "budget_status"
  >;
  totalCostFen: null;
  note: string;
};
export function estimateViralCollection(): Promise<ViralCollectionEstimate> {
  return adminRead(
    "/api/control/viral/collection/estimate",
    "读取采集预估失败",
  );
}

export async function updateViralVideoAvailability(
  platform: "douyin" | "wechat_channels",
  videoId: string,
  status: "AVAILABLE" | "HIDDEN" | "UNAVAILABLE",
  reason: string,
  idempotencyKey?: string,
): Promise<{ platform: string; video_id: string; status: string }> {
  return adminWrite(
    `/api/control/viral/videos/${encodeURIComponent(platform)}/${encodeURIComponent(videoId)}/availability`,
    { status },
    reason,
    "更新爆款视频可用状态失败",
    idempotencyKey,
    "PATCH",
  );
}

export async function collectViralNow(
  reason: string,
  idempotencyKey?: string,
  expectedEstimateSnapshot?: string,
): Promise<{ queued: boolean }> {
  return adminWrite(
    "/api/control/viral/collect",
    expectedEstimateSnapshot
      ? { expected_estimate_snapshot: expectedEstimateSnapshot }
      : {},
    reason,
    "立即采集失败",
    idempotencyKey,
    "POST",
  );
}

// ---------------------------------------------------------------------------
// Operation rates (W10 — 费率管理：上游成本费率与对外售价)
// ---------------------------------------------------------------------------

export type CollectedViralVideo = {
  archive_status?: string | null;
  archive_error?: string | null;
  statistics_checked_at?: string | null;
  statistics_updated_at?: string | null;
  statistics_status?:
    | "updated"
    | "complete"
    | "partial"
    | "failed"
    | "failure"
    | "unknown";
  statistics_source?: string | null;
  statistics_retry_at?: string | null;
  cover_required?: boolean;
  cover_key?: string | null;
  /** 服务端下发的站内封面代理地址（已归档副本才有）；绝对化后再交给 <img>。 */
  cover_url?: string | null;
  platform: "douyin" | "wechat_channels" | "xiaohongshu";
  video_id: string;
  category: string;
  title: string;
  author: string;
  author_avatar?: string | null;
  verified?: boolean;
  tags?: string[];
  duration_ms: number;
  likes: number | null;
  /** 方案 P1 内容模块 C-1：客户使用计数（详情查看 / 文案提取 / 收藏）。 */
  usage_detail_count?: number;
  usage_copy_count?: number;
  usage_favorite_count?: number;
  comments: number | null;
  shares: number | null;
  collects: number | null;
  published_at: number | null;
  published_display?: string | null;
  like_display?: string | null;
  created_at: string;
  homepage_live?: boolean;
  homepage_pending?: boolean;
  content_state?:
    | "pending_prepare"
    | "prepare_failed"
    | "ready"
    | "featured"
    | "removed"
    | "blocked";
  customer_visible?: boolean;
  homepage_featured: boolean;
  collection_published: boolean;
  /** 人工「推送到前端」上架时间（UTC ISO）；空表示尚未由运营推送上架。 */
  pushed_at?: string | null;
  /** 置顶序：非空表示已置顶（越小越靠前）；置顶才写入，取消置顶归 NULL。 */
  homepage_rank?: number | null;
  media_status: string;
  storage_uri: string | null;
  /** 平台可见状态；列表接口未返回时按 AVAILABLE 处理。 */
  availability?: "AVAILABLE" | "HIDDEN" | "UNAVAILABLE";
};

/** 列表状态分段：与后端 `status` 查询参数一一对应，服务端过滤后再分页。 */
export type CollectedViralStatus = "ready" | "pending" | "failed" | "featured";

/**
 * 封面地址绝对化：服务端只给站内代理路径 `/api/viral/covers/...`（源站签名
 * 链接会过期且带 Referer 限制），管理端可能部署在与 API 不同的域名下，
 * 相对路径会打到前端自身而渲染成空图。在响应边界统一处理，页面直接用。
 */
function withManagedCover<T extends { cover_url?: string | null }>(item: T): T {
  return item.cover_url
    ? { ...item, cover_url: resolveManagedMediaUrl(item.cover_url) }
    : item;
}

/** 采集关键词单条新增（方案 P1 C-12）：不再先读后整表覆盖。 */
export function addViralKeyword(
  input: { platform: string; category: string; keyword: string },
  reason: string,
  idempotencyKey: string,
) {
  return adminWrite(
    "/api/control/viral/keywords",
    { ...input, confirm: true },
    reason,
    "加入采集关键词失败",
    idempotencyKey,
  );
}

export type ViralKeyword = {
  platform: "douyin" | "wechat_channels";
  category: string;
  keyword: string;
  enabled: boolean;
  limit: number | null;
};
export type ViralKeywordPerformance = ViralKeyword & {
  collected: number;
  featured: number;
  uses: number;
  details: number;
  copies: number;
  effect: "high" | "medium" | "low" | "unknown";
  lastRun: {
    status: "RUNNING" | "SUCCEEDED" | "FAILED";
    started_at: string;
    finished_at: string | null;
  } | null;
};
export type ViralKeywordPage = {
  items: ViralKeywordPerformance[];
  categories: string[];
  from: string;
  to: string;
  measurementStartedAt: string;
  coverageComplete: boolean;
  rule: string;
  effectRule: string;
};
export async function listViralKeywords(): Promise<ViralKeywordPage> {
  const response = await requestControl("/api/control/viral/keywords", {});
  if (!response.ok)
    throw await parseActivationError(response, "读取关键词经营数据失败");
  return response.json();
}
export function editViralKeyword(
  expected: ViralKeyword,
  replacement: ViralKeyword,
  reason: string,
  key: string,
) {
  return adminWrite(
    "/api/control/viral/keywords",
    { expected, replacement },
    reason,
    "保存关键词失败",
    key,
    "PATCH",
  );
}
export function addViralKeywords(
  keywords: ViralKeyword[],
  reason: string,
  key: string,
): Promise<{ added: number; duplicates: number; total: number }> {
  return adminWrite(
    "/api/control/viral/keywords/batch",
    { keywords },
    reason,
    "新增关键词失败",
    key,
  );
}
export function deleteViralKeyword(
  keyword: ViralKeyword,
  reason: string,
  key: string,
) {
  return adminWrite(
    "/api/control/viral/keywords/delete",
    { platform: keyword.platform, keyword: keyword.keyword },
    reason,
    "删除关键词失败",
    key,
  );
}

export async function listCollectedViralVideos(options: {
  platform?: string;
  status?: CollectedViralStatus;
  category?: string;
  uncategorized?: boolean;
  cohortStage?: "collected" | "prepared" | "homepage" | "detail";
  collectedFrom?: string;
  collectedTo?: string;
  attention?: "missing_cover" | "unknown_statistics";
  contentState?: CollectedViralVideo["content_state"];
  sourceKeyword?: string;
  publishedFrom?: string;
  publishedTo?: string;
  customerVisible?: boolean;
  hasUsage?: boolean;
  sort?: "created" | "likes" | "published" | "usage";
  query?: string;
  offset?: number;
}): Promise<{
  items: CollectedViralVideo[];
  total: number;
  categories: string[];
}> {
  const query = new URLSearchParams({
    limit: "25",
    offset: String(options.offset ?? 0),
  });
  if (options.platform) query.set("platform", options.platform);
  if (options.status) query.set("status", options.status);
  if (options.category) query.set("category", options.category);
  if (options.uncategorized) query.set("uncategorized", "true");
  if (options.cohortStage) query.set("cohort_stage", options.cohortStage);
  if (options.collectedFrom) query.set("collected_from", options.collectedFrom);
  if (options.collectedTo) query.set("collected_to", options.collectedTo);
  if (options.attention) query.set("attention", options.attention);
  if (options.contentState) query.set("content_state", options.contentState);
  if (options.sourceKeyword) query.set("source_keyword", options.sourceKeyword);
  if (options.publishedFrom) query.set("published_from", options.publishedFrom);
  if (options.publishedTo) query.set("published_to", options.publishedTo);
  if (options.customerVisible !== undefined)
    query.set("customer_visible", String(options.customerVisible));
  if (options.hasUsage !== undefined && options.hasUsage !== null)
    query.set("has_usage", String(options.hasUsage));
  if (options.sort && options.sort !== "created")
    query.set("sort", options.sort);
  if (options.query) query.set("query", options.query);
  const response = await requestControl(
    `/api/control/viral/videos?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取采集视频失败");
  const result = (await response.json()) as {
    items: CollectedViralVideo[];
    total: number;
    categories: string[];
  };
  return { ...result, items: result.items.map(withManagedCover) };
}

export function archiveCollectedViralVideo(
  video: CollectedViralVideo,
  reason: string,
  idempotencyKey: string,
  expectedCostSnapshot?: string,
) {
  return adminWrite(
    `/api/control/viral/videos/${encodeURIComponent(video.platform)}/${encodeURIComponent(video.video_id)}/archive`,
    { expected_cost_snapshot: expectedCostSnapshot },
    reason,
    "提交转存失败",
    idempotencyKey,
    "POST",
  );
}

export function curateViralVideo(
  video: CollectedViralVideo,
  action:
    | "feature"
    | "unfeature"
    | "delete"
    | "block"
    | "pin"
    | "unpin"
    | "prepare",
  reason: string,
  idempotencyKey: string,
  expectedCostSnapshot?: string,
) {
  return adminWrite<{
    homepage_featured: boolean;
    queued_for_preparation?: boolean;
    homepage_rank?: number | null;
  }>(
    `/api/control/viral/videos/${encodeURIComponent(video.platform)}/${encodeURIComponent(video.video_id)}/curation`,
    { action, expected_cost_snapshot: expectedCostSnapshot },
    reason,
    "更新爆款视频失败",
    idempotencyKey,
    "PATCH",
  );
}

export type ViralBatchCurationResult = {
  action: "feature" | "unfeature" | "delete" | "prepare" | "push";
  count: number;
  queued_count?: number;
  items: {
    platform: string;
    video_id: string;
    homepage_featured?: boolean;
    deleted?: boolean;
    published?: boolean;
    queued_for_preparation?: boolean;
    customer_visible?: boolean;
    publication_state?:
      | "visible"
      | "preparing"
      | "scheduled"
      | "failed"
      | "hidden"
      | "unknown";
    task_id?: string | null;
  }[];
};

/**
 * 批量策展：一次请求对多条视频做同一动作。服务端整批同事务，任何一条不
 * 满足条件就整批取消（不会出现「删了一半」），审计按条落账。
 * push（推送到前端）：素材就绪的当场上架，未就绪的排队转存后就绪自动上架。
 */
export function curateViralVideosBatch(
  items: Pick<CollectedViralVideo, "platform" | "video_id">[],
  action:
    | "feature"
    | "unfeature"
    | "delete"
    | "prepare"
    | "hide"
    | "block"
    | "push",
  reason: string,
  idempotencyKey: string,
  expectedCostSnapshot?: string,
): Promise<ViralBatchCurationResult> {
  return adminWrite<ViralBatchCurationResult>(
    "/api/control/viral/videos/curation:batch",
    {
      action,
      expected_cost_snapshot: expectedCostSnapshot,
      items: items.map((item) => ({
        platform: item.platform,
        video_id: item.video_id,
      })),
    },
    reason,
    "批量操作爆款视频失败",
    idempotencyKey,
    "POST",
  );
}

// ---------------------------------------------------------------------------
// 爆款视频库概览（管理端）：数字卡与采集计划
// ---------------------------------------------------------------------------

export type ViralLibraryOverview = {
  missing_cover?: number;
  content_total: number;
  archive_ready: number;
  homepage_featured: number;
  pending_archive: number;
  archive_failed: number;
  added_today: number;
  last_created_at: string | null;
  collection_enabled: boolean;
  keyword_count: { douyin: number; wechat_channels: number };
  next_collection_at: string | null;
  collection_interval_days: number;
  last_fetched_at: string | null;
};

export async function viralLibraryOverview(): Promise<ViralLibraryOverview> {
  const response = await requestControl("/api/control/viral/overview", {});
  if (!response.ok)
    throw await parseActivationError(response, "读取爆款视频概览失败");
  return response.json();
}

export type ViralHomepageVideo = CollectedViralVideo & {
  homepage_live: boolean;
  homepage_starts_at: string | null;
  homepage_ends_at: string | null;
  homepage_featured_at: string | null;
  opens_after_homepage?: number | null;
};

export type ViralContentOverview = {
  from: string;
  to: string;
  platform?: string | null;
  measurementStartedAt: string;
  cohortRule: string;
  historyNote: string;
  funnel: Array<{
    stage: "collected" | "prepared" | "homepage" | "detail";
    name: string;
    count: number;
    conversion: number | null;
  }>;
  // 漏斗口径为全来源（关键词采集/管理端搜索/客户导入/迁移回填）后的来源分布。
  sourcesByKind: Array<{
    sourceKind: string;
    videos: number;
  }>;
  finance: {
    knownRevenueFen: number;
    unknownRevenueCount: number;
    revenueFen: number | null;
    knownCostFen: number;
    unknownCostCount: number;
    costFen: number | null;
    grossFen: number | null;
    grossRate: number | null;
    countingRule: string;
  };
  topVideos: Array<{
    platform: string;
    video_id: string;
    title: string | null;
    requests: number;
  }>;
  bestKeywords: Array<{
    keyword: string;
    platform: string;
    collected: number;
    used: number;
  }>;
  worstKeywords: Array<{
    keyword: string;
    platform: string;
    collected: number;
    used: number;
  }>;
  keywordRule: string;
};
export async function getViralContentOverview(
  from?: string,
  to?: string,
  platform?: string,
): Promise<ViralContentOverview> {
  const query = new URLSearchParams();
  if (from) query.set("from", from);
  if (to) query.set("to", to);
  if (platform) query.set("platform", platform);
  const response = await requestControl(
    `/api/control/viral/content-overview?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取内容经营数据失败");
  return response.json();
}
export type ViralHomepage = {
  platform: "douyin" | "wechat_channels";
  revision?: string;
  items: ViralHomepageVideo[];
  preparing?: ViralHomepageVideo[];
  measurement_started_at?: string;
  preview: ViralHomepageVideo[];
  preview_limit: number;
  capacity: number | null;
  counting_rule: string;
};
export async function getViralHomepage(
  platform: ViralHomepage["platform"],
): Promise<ViralHomepage> {
  const response = await requestControl(
    `/api/control/viral/homepage?platform=${platform}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取首页编排失败");
  const result = (await response.json()) as ViralHomepage;
  return {
    ...result,
    items: result.items.map(withManagedCover) as ViralHomepageVideo[],
    preparing: result.preparing?.map(withManagedCover) as ViralHomepageVideo[],
    preview: result.preview.map(withManagedCover) as ViralHomepageVideo[],
  };
}
export function moveViralHomepage(
  platform: ViralHomepage["platform"],
  video_id: string,
  position: number,
  expected_revision: string,
  key: string,
) {
  return adminWrite(
    "/api/control/viral/homepage/move",
    { platform, video_id, position, expected_revision },
    "调整首页顺序",
    "保存首页顺序失败",
    key,
  );
}

export function reorderViralHomepage(
  platform: ViralHomepage["platform"],
  video_ids: string[],
  expected_video_ids: string[],
  key: string,
) {
  return adminWrite(
    "/api/control/viral/homepage/order",
    { platform, video_ids, expected_video_ids },
    "调整首页顺序",
    "保存首页顺序失败",
    key,
    "PUT",
  );
}
export function scheduleViralHomepage(
  video: ViralHomepageVideo,
  starts_at: string | null,
  ends_at: string | null,
  key: string,
) {
  return adminWrite(
    `/api/control/viral/homepage/${video.platform}/${encodeURIComponent(video.video_id)}/schedule`,
    {
      starts_at,
      ends_at,
      expected_starts_at: video.homepage_starts_at,
      expected_ends_at: video.homepage_ends_at,
    },
    "设置首页排期",
    "保存首页排期失败",
    key,
    "PATCH",
  );
}

export function refreshCollectedVideoStatistics(
  video: Pick<CollectedViralVideo, "video_id">,
  key: string,
  expectedCostSnapshot?: string,
) {
  return adminWrite<
    Pick<
      CollectedViralVideo,
      | "likes"
      | "comments"
      | "shares"
      | "collects"
      | "statistics_checked_at"
      | "statistics_retry_at"
      | "statistics_updated_at"
      | "statistics_source"
    > & { statistics_status: "complete" | "partial" | "failure" }
  >(
    `/api/control/viral/videos/wechat_channels/${encodeURIComponent(video.video_id)}/statistics`,
    { expected_cost_snapshot: expectedCostSnapshot },
    "管理端补齐视频号互动数据",
    "获取互动数据失败",
    key,
    "POST",
    45_000,
  );
}

export async function previewCollectedViralVideo(
  video: CollectedViralVideo,
): Promise<{ url: string }> {
  const response = await requestControl(
    `/api/control/viral/videos/${encodeURIComponent(video.platform)}/${encodeURIComponent(video.video_id)}/preview`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取视频预览失败");
  return response.json();
}

export type ViralVideoBusinessDetails = {
  video: CollectedViralVideo;
  media: Record<
    "audio" | "video",
    {
      status: string;
      ready: boolean;
      errorCode: string | null;
      updatedAt: string | null;
    }
  >;
  copy: { text: string; updatedAt: string } | null;
  sourceDescription: string | null;
  originalUrl: string | null;
  sourceKeywords: string[];
  relatedVideos: CollectedViralVideo[];
  business: {
    window: string;
    countingRule: string;
    detailAccounts: number;
    copyAccounts: number;
    favoriteAccounts: number;
    chargedCredits: number;
    revenueFen: number | null;
    knownRevenueFen: number;
    unknownRevenueOperations: number;
    collectionCostFen: number | null;
    attributedDataCalls?: number;
    transcriptionCalls?: number;
    knownTranscriptionCostFen?: number;
    unknownTranscriptionCostCalls?: number;
    knownDataCostFen?: number;
    unknownDataCostCalls?: number;
    pendingDataCostCalls?: number;
    costNote: string;
    customerTotal: number;
    offset: number;
    limit: number;
    customers: Array<{
      walletOwnerId: string;
      name: string;
      detailAuthorized: boolean;
      copyAuthorized: boolean;
      chargedCredits: number;
      revenueFen: number | null;
      knownRevenueFen: number;
      unknownRevenueOperations: number;
      lastUsedAt: string;
      actors: Array<{ id: string; name: string }>;
    }>;
  };
};

export async function getViralVideoBusinessDetails(
  video: Pick<CollectedViralVideo, "platform" | "video_id">,
  offset = 0,
): Promise<ViralVideoBusinessDetails> {
  const response = await requestControl(
    `/api/control/viral/videos/${encodeURIComponent(video.platform)}/${encodeURIComponent(video.video_id)}/details?offset=${offset}&limit=20`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取视频经营详情失败");
  const result: ViralVideoBusinessDetails = await response.json();
  return {
    ...result,
    video: withManagedCover(result.video),
    relatedVideos: result.relatedVideos.map(withManagedCover),
  };
}

// ---------------------------------------------------------------------------
// 爆款实时搜索（管理端）：外呼上游并把命中视频并入内容池
// ---------------------------------------------------------------------------

export type AdminViralSearchTimeRange = "all" | "day" | "week" | "half_year";

export type AdminViralSearchResult = {
  items: CollectedViralVideo[];
  cursor: string | null;
  hasMore: boolean;
  keyword: string;
  platform: string;
  timeRange: string;
};

export type AdminViralLinkImportResult = {
  items: CollectedViralVideo[];
  platform: string;
  videoId: string;
  /** false = 平台转存槽位被占用：条目已入库，需稍后手动转存 */
  archiveQueued: boolean;
};

/**
 * 管理端实时搜索：走管理端写契约（confirm + reason + 幂等键），结果直接
 * upsert 进内容池，但**不扣任何客户积分**（供应商成本记平台账）。响应行
 * 与爆款视频库同构，可继续转存 / 展示到首页。
 */
export async function adminSearchViralVideos(
  payload: {
    keyword: string;
    platform: "douyin" | "wechat_channels";
    time_range: AdminViralSearchTimeRange;
    cursor?: string;
  },
  reason: string,
  idempotencyKey: string,
  expectedCostSnapshot?: string,
): Promise<AdminViralSearchResult> {
  const result = await adminWrite<AdminViralSearchResult>(
    "/api/control/viral/search",
    { ...payload, expected_cost_snapshot: expectedCostSnapshot },
    reason,
    "搜索爆款视频失败",
    idempotencyKey,
    "POST",
    // 与客户侧搜索同量级：上游检索 + 并发归档封面，远慢于普通管理读。
    240_000,
  );
  // 命中行与爆款视频库同构，封面同样是站内代理地址，必须一并绝对化后再 `<img>`。
  return { ...result, items: result.items.map(withManagedCover) };
}

/** 解析预检结果（不入库）：确认弹窗的数据源。 */
export type AdminViralLinkResolveResult = {
  platform: "douyin" | "wechat_channels" | "xiaohongshu";
  videoId: string;
  title: string;
  author: string;
  authorAvatar: string | null;
  verified: boolean;
  coverUrl: string | null;
  durationMs: number;
  likes: number | null;
  comments: number | null;
  shares: number | null;
  collects: number | null;
  publishedAt: number | null;
  tags: string[];
};

/**
 * 管理端链接解析预检：只解析不入库，返回确认弹窗所需的全量字段
 * （含豆一豆 other 子对象的互动计数）。与采集同量级的解析外呼.
 */
export async function adminResolveViralLink(
  url: string,
): Promise<AdminViralLinkResolveResult> {
  const response = await requestControl(
    "/api/control/viral/link-resolve",
    {
      method: "POST",
      // 控制面 POST 强制 CSRF（autoCsrfForWrites=false），缺头即 403
      // ADMIN_CSRF_REQUIRED——reconcileFirstFrameTask 的同类教训。
      headers: { [CSRF_HEADER]: requireCsrfToken() },
      body: JSON.stringify({ url }),
    },
    // 解析通道外呼（视频号为三步链）+ 短链 302 还原，同采集量级。
    240_000,
  );
  if (!response.ok) throw await parseActivationError(response, "链接解析失败");
  return response.json();
}

/** 确认弹窗回传的覆盖字段：留空的字段不传（沿用解析结果）。 */
export type AdminViralLinkOverrides = {
  title?: string;
  author?: string;
  likes?: number;
  comments?: number;
  shares?: number;
  collects?: number;
  tags?: string[];
};

/**
 * 管理端粘贴链接采集：解析（抖音 / 小红书 / 视频号）→ 入内容池 → 入队媒体
 * 转存主存储（转存完成自动上架），加盟商播放与复刻都走自有签名链接。不计
 * 客户积分；archiveQueued=false 表示平台转存槽位被占用，条目已入库、需稍后
 * 重新提交同一链接。overrides 为确认弹窗回传的覆盖字段.
 */
export async function adminImportViralLink(
  url: string,
  reason: string,
  idempotencyKey: string,
  overrides: AdminViralLinkOverrides = {},
): Promise<AdminViralLinkImportResult> {
  const body: Record<string, unknown> = { url, ...overrides };
  const result = await adminWrite<AdminViralLinkImportResult>(
    "/api/control/viral/link-import",
    body,
    reason,
    "链接采集失败",
    idempotencyKey,
    "POST",
    // 与搜索同量级：解析通道外呼（视频号为三步链）+ 封面归档，远慢于普通读。
    240_000,
  );
  return { ...result, items: result.items.map(withManagedCover) };
}

export async function adminUploadViralVideo(
  data: FormData,
  idempotencyKey: string,
): Promise<{
  platform: "douyin" | "wechat_channels" | "xiaohongshu";
  videoId: string;
  autoPublished: boolean;
}> {
  data.set("confirm", "true");
  data.set("reason", "上传爆款视频");
  const response = await requestControl(
    "/api/control/viral/uploads",
    {
      method: "POST",
      headers: {
        [CSRF_HEADER]: requireCsrfToken(),
        [IDEMPOTENCY_KEY_HEADER]: idempotencyKey,
      },
      body: data,
    },
    900_000,
  );
  if (!response.ok) throw await parseActivationError(response, "视频上传失败");
  return response.json();
}

// ---------------------------------------------------------------------------
// 用户搜索发现（管理端）：每日聚合 + 关键词下钻明细
// ---------------------------------------------------------------------------

export type ViralDiscoverySummary = {
  keyword: string;
  platform: "douyin" | "wechat_channels";
  discoveries: number;
  users: number;
  videos: number;
  searches?: number | null;
  zero_results?: number;
  inventory?: number;
  configured?: boolean;
  collectionEnabled?: boolean | null;
  trend?: { date: string; searches: number | null; partial: boolean }[];
};

export type ViralRecycleVideo = CollectedViralVideo & {
  deleted_at: string;
  restore_before: string;
  restorable: boolean;
};

export function listViralRecycleBin(offset = 0) {
  return adminRead<{ items: ViralRecycleVideo[]; total: number; rule: string }>(
    `/api/control/viral/recycle?offset=${offset}&limit=25`,
    "读取回收站失败",
  );
}

export function restoreViralVideo(
  video: ViralRecycleVideo,
  reason: string,
  key: string,
) {
  return adminWrite(
    `/api/control/viral/videos/${encodeURIComponent(video.platform)}/${encodeURIComponent(video.video_id)}/restore`,
    { confirm: true },
    reason,
    "恢复视频失败",
    key,
  );
}

export type ViralDiscoveryAggregate = {
  date: string;
  from?: string;
  to?: string;
  measurementStartedAt?: string | null;
  countingRule?: string;
  categories?: string[];
  inventoryRule?: string;
  priorityRule?: string;
  hitRecords?: number;
  total: number;
  users: number;
  videos: number;
  keywords: ViralDiscoverySummary[];
};

export async function listViralDiscoveries(
  date: string,
  range?: { from: string; to: string },
): Promise<ViralDiscoveryAggregate> {
  // 方案 P1 客户需求洞察：给了 range 就按区间聚合（近 7/30 天），
  // 否则回落到单日 date，兼容既有调用。
  const query = range
    ? `from=${encodeURIComponent(range.from)}&to=${encodeURIComponent(range.to)}`
    : `date=${encodeURIComponent(date)}`;
  const response = await requestControl(
    `/api/control/viral/discoveries?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取搜索发现失败");
  return response.json();
}

export type ViralDiscoveryDetail = {
  keyword: string;
  platform: "douyin" | "wechat_channels";
  videoId: string;
  discoveries: number;
  users: number;
  lastSearchedAt: string;
  /** 内容池里已删除或从未入库的视频为 null，此时只能查看不能操作。 */
  video: CollectedViralVideo | null;
};

export async function listViralDiscoveryDetails(options: {
  date: string;
  from?: string;
  to?: string;
  keyword?: string;
  platform?: string;
  offset?: number;
  limit?: number;
}): Promise<{ date: string; total: number; items: ViralDiscoveryDetail[] }> {
  const query = new URLSearchParams({ date: options.date });
  if (options.from && options.to) {
    query.delete("date");
    query.set("from", options.from);
    query.set("to", options.to);
  }
  if (options.keyword) query.set("keyword", options.keyword);
  if (options.platform) query.set("platform", options.platform);
  query.set("offset", String(options.offset ?? 0));
  query.set("limit", String(options.limit ?? 20));
  const response = await requestControl(
    `/api/control/viral/discoveries/detail?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "读取搜索发现明细失败");
  const result = (await response.json()) as {
    date: string;
    total: number;
    items: ViralDiscoveryDetail[];
  };
  return {
    ...result,
    items: result.items.map((item) => ({
      ...item,
      video: item.video ? withManagedCover(item.video) : null,
    })),
  };
}

export type ViralDemandCustomer = {
  user_id: string;
  customer_user_id: string | null;
  username: string | null;
  display_name: string | null;
  searches: number | null;
  zero_results: number | null;
  videos: number;
  last_searched_at: string;
};
export function listViralDemandCustomers(options: {
  from: string;
  to: string;
  keyword: string;
  platform: string;
  offset: number;
}): Promise<{
  items: ViralDemandCustomer[];
  total: number;
  countingRule: string;
}> {
  return adminRead(
    `/api/control/viral/discoveries/customers?${new URLSearchParams({ ...options, offset: String(options.offset), limit: "20" })}`,
    "读取搜索客户失败",
  );
}

// ---------------------------------------------------------------------------
// Dashboard summary (W15 — 总览仪表盘)
// ---------------------------------------------------------------------------

export type DashboardTrendPoint = {
  day: string;
  succeeded: number;
  failed: number;
};

export type DashboardSummary = {
  today: {
    generation_count: number;
    succeeded: number;
    success_rate_pct?: number | null;
    output_seconds?: number;
    cost_fen?: number | null;
    revenue_fen?: number | null;
    gross_fen?: number | null;
    margin_pct?: number | null;
    pending_operations?: number;
    unknown_revenue_operations?: number;
    legacy_cost_records?: number;
    legacy_settlements?: number;
    active_customers: number;
    recharge_fen: number;
    recharge_orders?: number;
  };
  trend: Array<
    DashboardTrendPoint & {
      cost_fen?: number | null;
      legacy_cost_records?: number;
    }
  >;
  todos: {
    failed_tasks_7d: number;
    /** 视频拆解失败（7 天）；与 failed_tasks_7d 分开统计：「生成」口径不含拆解。 */
    analysis_failures_7d?: number;
    /** 拆解失败原因聚合（最多 3 条），回答「上游为什么拒绝、能不能重试」。 */
    analysis_failure_reasons?: Array<{
      error_code: string | null;
      failure_phase: string | null;
      reason: string | null;
      count: number;
    }>;
    reconciliation_problems: number;
    unconfigured_rates?: number;
    unknown_cost_records?: number;
    /** 工单未结案（待处理 + 处理中）。 */
    open_tickets?: number;
    /** 待支付充值订单（与订单页「待支付」筛选同口径）。 */
    pending_orders?: number;
    /** 队列需人工处理：口播隔离区 + 卡住的素材准备。 */
    queue_attention?: number;
    frozen_billing_reviews?: number;
    /** 内容素材准备失败条数。 */
    content_prepare_failed?: number;
    /** 当前命中的告警条数；告警聚合不可用时为 null。 */
    active_alerts?: number | null;
  };
};

export async function getDashboardSummary(): Promise<DashboardSummary> {
  const response = await requestControl("/api/control/dashboard/summary", {});
  if (!response.ok) {
    throw await parseActivationError(response, "读取仪表盘失败");
  }
  return (await response.json()) as DashboardSummary;
}

// ---------------------------------------------------------------------------
// 付费探针（管理端入口）—— POST /api/control/settings/providers/{provider}/paid-test
// ---------------------------------------------------------------------------

// 探针一次最长要等：服务端最多依次调用供应商两次（提交 + 回查），每次最长 90 秒。
// 取 200 秒既覆盖最坏情况，又小于网关 300 秒的读超时；默认 5 秒会在服务端还在
// 执行时就把请求掐掉，操作者再点一次就是第二笔真实费用。
const PAID_PROBE_TIMEOUT_MS = 200_000;

// 结果未确认的探针：按服务保留幂等键与当时的操作原因，见 paidTestControlProvider。
const unresolvedPaidProbes = new Map<
  ProviderName,
  { reason: string; key: string }
>();

/**
 * 这次探针有没有拿到服务端的明确回应。
 *
 * 没有回应（超时、断网，错误上没有 HTTP 状态）算「未确认」；网关自己答的 5xx
 * （没有业务错误码）也算——它不能证明业务进程没跑。业务进程返回的失败都带错误码。
 */
function paidProbeOutcomeIsUnconfirmed(error: unknown): boolean {
  if (!(error instanceof AdminControlError)) return true;
  if (error.status === undefined) return true;
  return error.status >= 500 && error.code === undefined;
}

/**
 * 向供应商发起一次**计费**探针调用，验证该服务的账号能否真正跑通。
 *
 * 与免费的 `connection-test` 不同，付费探针可能真实扣费，所以服务端按「敏感写」
 * 受理：必须带 `Idempotency-Key` + `confirm: true` + 非空 `reason`，并在同一
 * 事务里写一条 `provider_settings.paid_test` 审计。因此本封装走 `adminWrite`：
 * `requestControl` 不会自动补 `X-Admin-CSRF`，而控制面上的 POST 是 CSRF 门
 * （缺头即 403 `ADMIN_CSRF_REQUIRED`——reconcileFirstFrameTask 的同类教训）。
 *
 * 幂等键在这里不是仪式而是防重复扣费：服务端只在探针**成功**时保存快照，同一个键
 * 的重试会回放首次结果（`X-Idempotent-Replay: true`），不会第二次真的调用供应商；
 * 探针失败会整体回滚，此时重试本来就会重新执行，键换不换都无所谓。
 *
 * 真正危险的是「请求发出后没拿到回应」（超时、断网）：服务端可能仍在执行、随后
 * 成功并已计费，操作者再点一次若换了新键就是第二笔真实费用。所以这里只在这种
 * 「结果未确认」的情形下按服务保留同一个键，并要求用同一个操作原因重试（原因是
 * 请求指纹的一部分，换了原因服务端会判为键冲突）；一旦拿到服务端的明确回应
 * （成功或带错误码的失败）就释放，下一次是全新的操作。刷新页面会丢失这份记忆。
 *
 * 现状：数字人口播与视频生成已接入真实客户端，执行会真实提交一次最小计费调用
 * （分别是短文本语音合成、4 秒 768P 纯文本视频任务），可能产生供应商侧费用；
 * 其余服务尚未接入，对它们服务端恒抛
 * 501 `PROVIDER_TEST_NOT_IMPLEMENTED`，不会创建供应商任务、不会产生任何费用。
 * 调用方必须按服务如实呈现，不得对未接入的服务提示「会产生真实费用」。
 */
export async function paidTestControlProvider(
  provider: ProviderName,
  reason: string,
): Promise<ProviderTestResult> {
  const pending = unresolvedPaidProbes.get(provider);
  if (pending && pending.reason !== reason) {
    throw new AdminActivationError(
      `上一次付费探针的结果尚未确认（请求超时或网络中断），服务端可能已经执行并产生费用。请使用与上次相同的操作原因「${pending.reason}」重试：服务端会回放首次结果，不会重复计费。`,
    );
  }
  const idempotencyKey = pending?.key ?? newIdempotencyKey();
  unresolvedPaidProbes.set(provider, { reason, key: idempotencyKey });
  try {
    const result = await adminWrite<ProviderTestResult>(
      `/api/control/settings/providers/${encodeURIComponent(provider)}/paid-test`,
      {},
      reason,
      "付费探针执行失败",
      idempotencyKey,
      "POST",
      PAID_PROBE_TIMEOUT_MS,
    );
    unresolvedPaidProbes.delete(provider);
    return result;
  } catch (error) {
    if (!paidProbeOutcomeIsUnconfirmed(error)) {
      unresolvedPaidProbes.delete(provider);
      throw error;
    }
    throw new AdminActivationError(
      "付费探针的结果未能确认（请求超时或网络中断）：服务端可能仍在执行并已产生费用。请稍后使用相同的操作原因重试——服务端会回放首次结果，不会重复计费——并核对账单。",
    );
  }
}

export async function downloadBillingCsv(
  query: string,
  reviews = false,
): Promise<string> {
  const response = await requestControl(
    `/api/control/billing/${reviews ? "reviews/export" : "export"}?${query}`,
    {},
  );
  if (!response.ok)
    throw await parseActivationError(response, "导出经营明细失败");
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = reviews ? "凭证核对清单.csv" : "逐项经营明细.csv";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return response.headers.get("X-Export-Truncated") === "true"
    ? "已导出前 5000 条；请缩小日期范围后分批导出。"
    : "明细已导出。";
}

/** 一次报表导出请求要看清的上下文：默认「本月至今」之外的窗口由调用方给出。 */
export type BillingReportExportInput = {
  start_date: string;
  end_date: string;
};

export type BillingReportExport = {
  /** 服务端 Content-Disposition 给出的带时间戳文件名。 */
  filename: string;
  bytes: number;
};

/** 90 天窗口的报表要跑完整计费明细，5 秒默认等待不够（对齐 api.ts 的长任务口径）。 */
const REPORT_EXPORT_TIMEOUT_MS = 120_000;
const REPORT_EXPORT_PATH = "/api/control/reports/export";

function exportFilename(response: Response, fallback: string): string {
  const header = response.headers.get("Content-Disposition") ?? "";
  const match = /filename="?([^";]+)"?/i.exec(header);
  return match?.[1]?.trim() || fallback;
}

/**
 * 导出计费统计报表（`POST /api/control/reports/export`，CSV + gzip）。
 *
 * 该端点是 POST 却返回二进制流，所以走不了 `adminWrite`（它按 JSON 解析响应），
 * 但鉴权口径相同：AdminWriter + X-Admin-CSRF，必须经写通道取 CSRF 令牌。
 * 请求体只发 `ExportRequest` 契约字段——服务端既不接收也不消费 `reason`，
 * 补一个被丢弃的原因只会制造「已经留痕」的错觉（同 GenerationRecordsPage
 * 对账入口的既有裁决），因此这里不放开原因输入。
 * 窗口 ≤90 天由服务端校验；页面侧另有同样的前置拦截。
 */
export async function exportBillingReportCsv(
  input: BillingReportExportInput,
  idempotencyKey?: string,
): Promise<BillingReportExport> {
  const csrf = requireCsrfToken();
  const response = await requestControl(
    REPORT_EXPORT_PATH,
    {
      method: "POST",
      headers: {
        [CSRF_HEADER]: csrf,
        [IDEMPOTENCY_KEY_HEADER]: idempotencyKey ?? newIdempotencyKey(),
      },
      body: JSON.stringify({
        format: "csv",
        start_date: input.start_date,
        end_date: input.end_date,
        service_types: ["all"],
      }),
    },
    REPORT_EXPORT_TIMEOUT_MS,
  );
  if (!response.ok) {
    throw await parseActivationError(response, "导出计费报表失败");
  }
  const blob = await response.blob();
  const filename = exportFilename(response, "计费报表.csv.gz");
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return { filename, bytes: blob.size };
}

export interface RecentExport {
  at: string;
  actor: string;
  kind: string;
  label: string;
  filters: Record<string, string>;
}

/** 最近 10 次导出（谁、何时、什么范围），来自导出审计（整改 T42）。 */
export async function listRecentExports(): Promise<{ items: RecentExport[] }> {
  return adminRead("/api/control/reports/exports/recent", "读取导出记录失败");
}

export async function exportSummaryReportCsv(
  input: BillingReportExportInput & { kind: "business" | "funds" },
  idempotencyKey?: string,
): Promise<BillingReportExport> {
  const csrf = requireCsrfToken();
  const response = await requestControl(
    "/api/control/reports/summary/export",
    {
      method: "POST",
      headers: {
        [CSRF_HEADER]: csrf,
        [IDEMPOTENCY_KEY_HEADER]: idempotencyKey ?? newIdempotencyKey(),
      },
      body: JSON.stringify({
        kind: input.kind,
        start_date: input.start_date,
        end_date: input.end_date,
      }),
    },
    REPORT_EXPORT_TIMEOUT_MS,
  );
  if (!response.ok) {
    throw await parseActivationError(response, "导出计费报表失败");
  }
  const blob = await response.blob();
  const filename = exportFilename(response, "汇总报表.csv");
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return { filename, bytes: blob.size };
}

export type ViralOperationEstimateRequest = {
  action: "search" | "prepare" | "statistics" | "feature" | "archive" | "push";
  platform?: "douyin" | "wechat_channels";
  items?: Pick<CollectedViralVideo, "platform" | "video_id">[];
};
export type ViralOperationEstimate = {
  snapshot: string;
  unitCostFen: number | null;
  logicalCallsMax: number;
  normalRetryCallsMax: number;
  dataCostMaxFen: number | null;
  reusedVideos: number;
  mediaDownloadsMax: number;
  totalCostFen: null;
  note: string;
};
export function estimateViralOperation(payload: ViralOperationEstimateRequest) {
  return readViralOperationEstimate(payload);
}

export type ViralResourceRecord = {
  id: string;
  platform: string;
  video_id: string;
  label: string;
  kind: string;
  unit: string;
  quantity: number | string | null;
  state: string;
  created_at: string;
  cost_fen: number | null;
  evidence: {
    id: string;
    bill_reference: string;
    reason: string;
    verified_at: string;
    operator_id: string;
  } | null;
};
export type ViralResourceSummary = {
  records: ViralResourceRecord[];
  total: number;
  offset: number;
  limit: number;
  components: Array<{
    kind: string;
    label: string;
    unit: string;
    events: number;
    knownQuantity: number | string;
    unknownQuantityEvents: number;
    knownCostFen: number;
    unknownCostEvents: number;
    costFen: number | null;
  }>;
  knownCostFen: number;
  costFen: number | null;
  coverageComplete: boolean;
  missingEvidence: string[];
  countingRule: string;
};
export function getViralResourceEvents(options: {
  platform?: string;
  videoId?: string;
  from?: string;
  to?: string;
  offset?: number;
}): Promise<ViralResourceSummary> {
  const query = new URLSearchParams({ offset: String(options.offset ?? 0) });
  if (options.platform) query.set("platform", options.platform);
  if (options.videoId) query.set("video_id", options.videoId);
  if (options.from) query.set("from", options.from);
  if (options.to) query.set("to", options.to);
  return adminRead(
    `/api/control/viral/resource-events?${query}`,
    "读取素材计量失败",
  );
}
export function verifyViralResourceCost(
  record: ViralResourceRecord,
  costFen: string,
  billReference: string,
  reason: string,
  key: string,
) {
  return adminWrite(
    `/api/control/viral/resource-events/${encodeURIComponent(record.id)}/verify-cost`,
    {
      cost_fen: costFen,
      bill_reference: billReference,
      expected_evidence_id: record.evidence?.id ?? null,
    },
    reason,
    "账单核对失败",
    key,
  );
}
async function readViralOperationEstimate(
  payload: ViralOperationEstimateRequest,
): Promise<ViralOperationEstimate> {
  const response = await requestControl(
    "/api/control/viral/operations/estimate",
    {
      method: "POST",
      // 同 link-resolve：控制面 POST 缺 CSRF 头即 403 ADMIN_CSRF_REQUIRED.
      headers: { [CSRF_HEADER]: requireCsrfToken() },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) throw await parseActivationError(response, "费用预估失败");
  return response.json();
}

// --- 账号诊断监控（只读）------------------------------------------------------

export interface AdminDiagnosisReport {
  id: string;
  user_id: string;
  wallet_owner_id: string;
  platform: string;
  sec_user_id: string | null;
  unique_id: string | null;
  input_url: string;
  status: "PENDING" | "RUNNING" | "SUCCEEDED" | "FAILED";
  data_level: "L1" | "L2" | null;
  score: number | null;
  tier: string | null;
  rating: string | null;
  error_code: string | null;
  error_message: string | null;
  is_free: boolean;
  idempotency_key: string | null;
  created_at: string;
  completed_at: string | null;
}

export interface AdminDiagnosisReportPage {
  items: AdminDiagnosisReport[];
  total: number;
  limit: number;
  offset: number;
  statusCounts: Record<string, number>;
}

export async function listAdminAccountDiagnosisReports(params: {
  status?: AdminDiagnosisReport["status"];
  secUserId?: string;
  limit?: number;
  offset?: number;
}): Promise<AdminDiagnosisReportPage> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.secUserId) query.set("sec_user_id", params.secUserId);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const suffix = query.toString();
  return adminRead<AdminDiagnosisReportPage>(
    `/api/control/account-diagnosis/reports${suffix ? `?${suffix}` : ""}`,
    "账号诊断监控数据读取失败",
  );
}
