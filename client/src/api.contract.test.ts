import { afterEach, beforeEach, expect, expectTypeOf, it, vi } from "vitest";
import {
  cancelSourceFrameTask,
  clearAdminCsrfToken,
  createScriptVersion,
  customerCreateSubAccount,
  customerForgotPassword,
  customerGetProfile,
  customerResetPassword,
  customerSendEmailBindCode,
  customerSetSubAccountQuota,
  customerUpdateProfile,
  customerUpdateSubAccount,
  deleteStudioDraft,
  getStudioStats,
  listPersonIdentities,
  markStudioMessagesRead,
  setAdminCsrfToken,
  setCustomerSessionToken,
  updateMaterial,
} from "./api";
import {
  AdminActivationError,
  approveDevicePairing,
  archiveActivationCode,
  createActivationCodeBatch,
  downloadActivationCodeExport,
  listActivationCodes,
  listAdminAccountDiagnosisReports,
  listCollectedViralVideos,
  listCustomerSessions,
  listSupportTickets,
  resumeActivationCode,
  resumeCustomer,
  retryGenerationRecord,
  revealActivationCode,
  revokeActivationCode,
  revokeDeviceCredential,
  suspendActivationCode,
  suspendCustomer,
  unbindDevice,
} from "./api.admin";
import type { JsonBody, JsonResult, Route } from "./apiQuery";
import type { components, paths } from "./generated/api";
import { measureContracts } from "./test/measureContracts";

const csrf = "mock-admin";
const mockWorkspaceSession = "mock-workspace";
const id = "a/b ?#%";
const encoded = "a%2Fb%20%3F%23%25";
const reason = "核对";
const key = "mock-retry";
const script = {
  source: "custom" as const,
  text: "文案",
  shot_card_version_id: "s1",
};
const result = { id: "mock" };
const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
  Response.json(result),
);

beforeEach(() => {
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
  setAdminCsrfToken(csrf);
  setCustomerSessionToken(mockWorkspaceSession);
});

afterEach(() => {
  clearAdminCsrfToken();
  setCustomerSessionToken(null);
  vi.unstubAllGlobals();
});

function requests() {
  return fetchMock.mock.calls.map(([url, init]) => ({
    url: url.replace("http://127.0.0.1:8000", ""),
    method: init.method,
    body: init.body,
    credentials: init.credentials,
    headers: Object.fromEntries(new Headers(init.headers)),
  }));
}

const actions = [
  [downloadActivationCodeExport, "activation-code-exports", "download"],
  [revealActivationCode, "activation-codes", "reveal"],
  [suspendActivationCode, "activation-codes", "suspend"],
  [resumeActivationCode, "activation-codes", "resume"],
  [revokeActivationCode, "activation-codes", "revoke"],
  [archiveActivationCode, "activation-codes", "archive"],
  [approveDevicePairing, "device-pairings", "approve"],
  [suspendCustomer, "customers", "suspend"],
  [resumeCustomer, "customers", "resume"],
  [unbindDevice, "devices", "unbind"],
  [revokeDeviceCredential, "devices", "revoke-credential"],
  [retryGenerationRecord, "generation-records", "retry"],
] as const;

it("工作台读写只使用当前会话，路径参数编码一次，保留原始请求体", async () => {
  await expect(getStudioStats()).resolves.toEqual(result);
  await listPersonIdentities();
  await createScriptVersion(id, script);
  await updateMaterial(id, { hidden: false, tags: null });
  await cancelSourceFrameTask(id);
  await deleteStudioDraft("copy");
  const headers = { authorization: `Bearer ${mockWorkspaceSession}` };
  const json = { ...headers, "content-type": "application/json" };
  expect(requests()).toEqual([
    { url: "/api/studio/stats", headers },
    { url: "/api/person-identities", headers },
    {
      url: `/api/projects/${encoded}/scripts`,
      method: "POST",
      headers: json,
      body: JSON.stringify(script),
    },
    {
      url: `/api/studio/materials/${encoded}`,
      method: "PATCH",
      headers: json,
      body: '{"hidden":false,"tags":null}',
    },
    {
      url: `/api/source-frame-tasks/${encoded}/cancel`,
      method: "POST",
      headers,
    },
    { url: "/api/studio/drafts/copy", method: "DELETE", headers },
  ]);
});

it("管理员动作逐项验证请求体和凭据，重试复用原键", async () => {
  for (const [action] of actions) {
    await expect(action(id, reason, key)).resolves.toEqual(result);
  }
  await retryGenerationRecord(id, reason, key);
  expect(requests()).toEqual(
    [...actions, actions[actions.length - 1]].map(([, group, action]) => ({
      url: `/api/control/${group}/${encoded}/${action}`,
      method: "POST",
      credentials: "include",
      body: '{"confirm":true,"reason":"核对"}',
      headers: {
        "content-type": "application/json",
        "idempotency-key": key,
        "x-admin-csrf": csrf,
      },
    })),
  );
});

it("管理筛选保留参数顺序、空尾缀、默认值和零值", async () => {
  await listActivationCodes({ include_archived: false });
  await listActivationCodes({
    search: "a b",
    status: "",
    batch_id: id,
    include_archived: true,
    limit: 0,
  });
  await listSupportTickets();
  await listSupportTickets({
    category: "a+b",
    userId: id,
    limit: 0,
    offset: 1,
  });
  await listCustomerSessions(id);
  await listCustomerSessions(id, { status: "live", limit: 0 });
  await listAdminAccountDiagnosisReports({});
  await listAdminAccountDiagnosisReports({ secUserId: id, offset: 0 });
  expect(requests()).toEqual(
    [
      "activation-codes?limit=50&offset=0",
      "activation-codes?batch_id=a%2Fb+%3F%23%25&search=a+b&include_archived=true&limit=0&offset=0",
      "support-tickets?",
      "support-tickets?category=a%2Bb&user_id=a%2Fb+%3F%23%25&limit=0&offset=1",
      `customers/${encoded}/sessions?`,
      `customers/${encoded}/sessions?status=live&limit=0`,
      "account-diagnosis/reports",
      "account-diagnosis/reports?sec_user_id=a%2Fb+%3F%23%25&offset=0",
    ].map((path) => ({
      url: `/api/control/${path}`,
      method: "GET",
      credentials: "include",
      headers: {},
    })),
  );
});

it("缺少管理员凭据时拒发，服务端拒绝和生成冲突保留各自的错误信息", async () => {
  clearAdminCsrfToken();
  await expect(suspendActivationCode(id, reason)).rejects.toMatchObject({
    code: "ADMIN_CSRF_UNAVAILABLE",
  });
  expect(fetchMock).not.toHaveBeenCalled();
  setAdminCsrfToken(csrf);
  fetchMock.mockResolvedValueOnce(
    Response.json(
      { detail: { code: "DENIED", message: "权限不足" } },
      { status: 403 },
    ),
  );
  await expect(suspendActivationCode(id, reason)).rejects.toEqual(
    new AdminActivationError("暂停激活码失败：权限不足（403）", 403, "DENIED"),
  );
  fetchMock.mockResolvedValueOnce(
    Response.json({ detail: { code: "SCRIPT_STALE" } }, { status: 409 }),
  );
  await expect(createScriptVersion(id, script)).rejects.toMatchObject({
    status: 409,
    code: "SCRIPT_STALE",
    message: "文案不是基于当前分镜保存的，请重新保存文案后再合成。",
  });
});

it("子账号和消息请求兼容生成契约，客户端保留更窄的可选字段", () => {
  type Schema = components["schemas"];
  expectTypeOf<Parameters<typeof customerCreateSubAccount>[1]>().toExtend<
    Schema["CreateSubAccountRequest"]
  >();
  expectTypeOf<Parameters<typeof customerUpdateSubAccount>[2]>().toExtend<
    Schema["UpdateSubAccountRequest"]
  >();
  expectTypeOf<
    Parameters<typeof customerUpdateSubAccount>[2]["is_active"]
  >().toEqualTypeOf<boolean | undefined>();
  expectTypeOf(markStudioMessagesRead).returns.resolves.toEqualTypeOf<
    Schema["StudioMessagesReadResponse"]
  >();
});

it("子账号写入保留零、false、显式清空与缺省值，独立携带客户身份", async () => {
  const credential = { kind: "session" as const, token: mockWorkspaceSession };
  await customerCreateSubAccount(credential, {
    username: "user",
    display_name: "子账号",
    monthly_quota_credits: 0,
  });
  await customerUpdateSubAccount(credential, id, { is_active: false });
  await customerSetSubAccountQuota(credential, id, null);
  const calls = requests();
  expect(calls.map(({ url, method, body }) => ({ url, method, body }))).toEqual(
    [
      {
        url: "/api/customer/sub-accounts",
        method: "POST",
        body: '{"username":"user","display_name":"子账号","monthly_quota_credits":0}',
      },
      {
        url: `/api/customer/sub-accounts/${encoded}`,
        method: "PATCH",
        body: '{"is_active":false}',
      },
      {
        url: `/api/customer/sub-accounts/${encoded}/quota`,
        method: "PUT",
        body: '{"monthly_quota_credits":null}',
      },
    ],
  );
  for (const { headers } of calls) {
    expect(headers).toEqual({
      authorization: `Bearer ${mockWorkspaceSession}`,
      "content-type": "application/json",
      "x-request-id": expect.any(String),
    });
  }
});

it("管理端保留旧筛选链接、显式 false 和批次确认的默认值", async () => {
  fetchMock.mockResolvedValueOnce(Response.json({ items: [], categories: [] }));
  await listCollectedViralVideos({
    customerVisible: false,
    hasUsage: false,
    query: id,
    offset: 0,
  });
  await createActivationCodeBatch(
    {
      name: "演示批次",
      face_value_fen: 100,
      credits: 1,
      quantity: 2,
      activation_expires_at: "2030-01-01",
      reason,
    },
    key,
  );
  const [list, batch] = requests();
  expect(list.url).toBe(
    "/api/control/viral/videos?limit=25&offset=0&customer_visible=false&has_usage=false&query=a%2Fb+%3F%23%25",
  );
  expect(batch.body).toBe(
    '{"name":"演示批次","face_value_fen":100,"credits":1,"quantity":2,"activation_expires_at":"2030-01-01","confirm_grant":false,"confirm":true,"reason":"核对"}',
  );
  expect(batch.headers["x-admin-csrf"]).toBe(csrf);
});

it("同一路径按方法区分读写，保留 202 回执和匿名请求", async () => {
  const credential = { kind: "session" as const, token: mockWorkspaceSession };
  await customerGetProfile(credential);
  await customerUpdateProfile(credential, "昵称");
  fetchMock.mockResolvedValueOnce(Response.json(result, { status: 202 }));
  await expect(customerForgotPassword("user")).resolves.toEqual(result);
  await customerResetPassword({
    account: "user",
    code: "mock-code",
    newPassword: "mock-value",
  });
  const auth = { authorization: `Bearer ${mockWorkspaceSession}` };
  const json = { "content-type": "application/json" };
  const calls = requests();
  expect(calls).toEqual([
    {
      url: "/api/customer/profile",
      method: "GET",
      headers: { ...auth, "x-request-id": expect.any(String) },
    },
    {
      url: "/api/customer/profile",
      method: "PATCH",
      headers: { ...auth, ...json, "x-request-id": expect.any(String) },
      body: '{"display_name":"昵称"}',
    },
    {
      url: "/api/customer/password/forgot",
      method: "POST",
      headers: { ...json, "x-request-id": expect.any(String) },
      body: '{"account":"user"}',
    },
    {
      url: "/api/customer/password/reset",
      method: "POST",
      headers: { ...json, "x-request-id": expect.any(String) },
      body: '{"account":"user","code":"mock-code","new_password":"mock-value"}',
    },
  ]);
  fetchMock.mockResolvedValueOnce(
    Response.json({ detail: { code: "DENIED" } }, { status: 403 }),
  );
  await expect(
    customerSendEmailBindCode(credential, "mock@example.test"),
  ).rejects.toMatchObject({
    status: 403,
    code: "DENIED",
    requestId: expect.any(String),
  });
});

it("按方法核对响应与请求体，排除不匹配的方法和多参数路径", () => {
  type Profile = paths["/api/customer/profile"];
  type Forgot = paths["/api/customer/password/forgot"]["post"];
  expectTypeOf(customerGetProfile).returns.resolves.toEqualTypeOf<
    Profile["get"]["responses"][200]["content"]["application/json"]
  >();
  expectTypeOf(customerUpdateProfile).returns.resolves.toEqualTypeOf<
    Profile["patch"]["responses"][200]["content"]["application/json"]
  >();
  expectTypeOf(customerForgotPassword).returns.resolves.toEqualTypeOf<
    Forgot["responses"][202]["content"]["application/json"]
  >();
  expectTypeOf<JsonBody<"/api/customer/profile", "patch">>().toEqualTypeOf<
    Profile["patch"]["requestBody"]["content"]["application/json"]
  >();
  expectTypeOf<JsonResult<"/api/customer/profile", "get">>().toEqualTypeOf<
    Profile["get"]["responses"][200]["content"]["application/json"]
  >();
  expectTypeOf<"/api/customer/password/forgot">().not.toExtend<Route<"get">>();
  expectTypeOf<"/api/task-references/:id/:id">().not.toExtend<Route<"get">>();
});

it("固定负载下每轮请求次数相同", async () => {
  const credential = { kind: "session" as const, token: mockWorkspaceSession };
  await measureContracts(
    async () => {
      const before = fetchMock.mock.calls.length;
      for (let i = 0; i < 10; i++) {
        await getStudioStats();
        await createScriptVersion(id, script);
        await updateMaterial(id, { hidden: false });
        await suspendActivationCode(id, reason, key);
        await listActivationCodes({ search: "a b", include_archived: true });
        await listSupportTickets({ userId: id, offset: 0 });
        await customerGetProfile(credential);
        await customerUpdateProfile(credential, "昵称");
        await customerForgotPassword("user");
        await customerSendEmailBindCode(credential, "mock@example.test");
      }
      expect(fetchMock.mock.calls.length - before).toBe(100);
    },
    () => fetchMock.mock.calls.length,
  );
});
