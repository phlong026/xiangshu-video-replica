import type { Branding } from "../branding";

export type CompanyMember = {
  id: string;
  display_name: string;
  username: string;
  member_type: "ADMIN" | "EMPLOYEE";
  is_active: boolean;
  businesses: string[];
  allow_api_keys: boolean;
  allow_publish_accounts: boolean;
  monthly_quota_credits: number | null;
  charged_credits: number;
  pending_count: number;
};

export type CompanySession = {
  tenant: Branding & {
    id: string;
    status: "ACTIVE" | "EXPIRED";
    valid_until: string;
    renewal_requested_at: string | null;
    balance_credits: number;
    reserved_credits: number;
    charged_credits: number;
    paid_fen: number;
    refunded_credits: number;
    pending_count: number;
    pending_payment_count: number;
    pending_refund_count: number;
    reconciliation_count: number;
  };
  members: CompanyMember[];
  recent_charges: {
    operation_id: string;
    completed_at: string;
    service: string;
    display_name: string;
    charged_credits: number;
  }[];
  businesses: Record<string, string>;
  csrf_token: string;
  user_id: string;
};

export class CompanySessionError extends Error {}

export type CompanyCharges = {
  items: CompanySession["recent_charges"];
  total_count: number;
  total_credits: number;
  limit: number;
  offset: number;
};

// 公司会话只随同源请求发送。登录和业务写均使用独立通道，不读取平台凭据。
export async function companyRequest<T>(
  path: string,
  method: "GET" | "POST" | "DELETE",
  body?: object,
  csrf?: string,
  key?: string,
  signal?: AbortSignal,
): Promise<T> {
  const csv = path.split("?")[0] === "charges.csv";
  const controller = new AbortController();
  const timer = window.setTimeout(
    () => controller.abort(),
    csv ? 60000 : 15000,
  );
  try {
    const response = await fetch(`/api/company/${path}`, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      headers: {
        "X-Company-Web": "1",
        ...(body && { "Content-Type": "application/json" }),
        ...(csrf && { "X-Company-CSRF": csrf }),
        ...(key && { "Idempotency-Key": key }),
      },
      body: body ? JSON.stringify(body) : undefined,
      signal: signal
        ? AbortSignal.any([signal, controller.signal])
        : controller.signal,
    });
    if (csv && response.ok) {
      if (response.headers.get("content-type")?.split(";")[0] !== "text/csv")
        throw new Error("账单文件格式异常，请稍后重试。");
      return (await response.blob()) as T;
    }
    const data = await response.json().catch(() => null);
    if (data?.detail?.code === "COMPANY_EXPIRED")
      throw new CompanySessionError(
        "公司授权已到期，请重新检查会话并申请续期。",
      );
    if (
      (response.status === 401 ||
        (response.status === 403 && path.startsWith("charges")) ||
        data?.detail?.code === "COMPANY_CSRF_INVALID") &&
      !(path === "session" && method === "POST")
    ) {
      throw new CompanySessionError("会话已失效，请重新登录。");
    }
    if (!response.ok || !data) {
      const message = data?.detail?.message;
      throw new Error(
        typeof message === "string"
          ? message
          : "公司管理服务暂不可用，请重试。",
      );
    }
    return data;
  } catch (error) {
    if (controller.signal.aborted || error instanceof TypeError)
      throw new Error("网络异常，请刷新后核对处理结果。");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}
