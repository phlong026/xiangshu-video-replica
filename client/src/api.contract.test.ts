import { afterEach, beforeEach, expect, expectTypeOf, it, vi } from "vitest";
import {
  type CustomerDeviceCredential,
  type CustomerSessionCredential,
  cancelSourceFrameTask,
  clearAdminCsrfToken,
  createScriptVersion,
  createViralImportTask,
  customerApproveDevicePairing,
  customerCreateRechargeOrder,
  customerCreateSubAccount,
  customerDismissDevicePairing,
  customerForgotPassword,
  customerGetProfile,
  customerGetRechargeOrder,
  customerListRechargePackages,
  customerListSubAccounts,
  customerListWalletLedger,
  customerResetPassword,
  customerSendEmailBindCode,
  customerSetSubAccountQuota,
  customerUpdateProfile,
  customerUpdateSubAccount,
  deleteProject,
  deleteStudioDraft,
  deleteStudioSavedScript,
  type getStudioDraft,
  getStudioStats,
  initiateReplicaPipeline,
  listGenerationBatches,
  listPersonIdentities,
  listReplicaPipelines,
  markStudioMessagesRead,
  quoteReplicaTotal,
  type ReplicaPipelineListPage,
  type ReplicaPipelineStatus,
  saveStudioSavedScript,
  setAdminCsrfToken,
  setCustomerSessionToken,
  updateMaterial,
} from "./api";
import {
  type AdjustmentWriteInput,
  AdminActivationError,
  approveDevicePairing,
  archiveActivationCode,
  type BillingReportExportInput,
  type CustomerListOptions,
  createActivationCodeBatch,
  deleteAnnouncement,
  downloadActivationCodeExport,
  getCustomerPricing,
  getFailureRateAlerts,
  listActivationCodes,
  listAdminAccountDiagnosisReports,
  listAdminRechargeOrders,
  listAdminWalletTransactions,
  listCollectedViralVideos,
  listCustomerSessions,
  listCustomers,
  listDevices,
  listSupportTickets,
  renewSoftwareLicense,
  resumeActivationCode,
  resumeCustomer,
  retryGenerationRecord,
  revealActivationCode,
  revokeActivationCode,
  revokeDeviceCredential,
  suspendActivationCode,
  suspendCustomer,
  unbindDevice,
  updateCustomerUnitPrice,
  updateRegistrationBonusSettings,
  updateTeamMember,
} from "./api.admin";
import type {
  ConfirmationPath,
  EmptyItem,
  JsonBody,
  JsonResult,
  Route,
} from "./apiQuery";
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

it("直接写入保留原始负载、管理员确认与权限检查", async () => {
  const input = { text: "文案", script_id: "s1", title: "标题", version: 1 };
  await saveStudioSavedScript(input);
  await updateRegistrationBonusSettings({ bonus_credits: 0 }, reason, key);
  await updateTeamMember(id, { is_active: false }, reason, key);
  const calls = requests();
  expect(calls[0]).toMatchObject({
    url: "/api/studio/saved-scripts",
    method: "POST",
    body: JSON.stringify(input),
  });
  for (const call of calls.slice(1)) {
    expect(call.headers).toMatchObject({
      "x-admin-csrf": csrf,
      "idempotency-key": key,
    });
    expect(call.credentials).toBe("include");
  }
  expect(calls[1]).toMatchObject({
    method: "PUT",
    body: JSON.stringify({ bonus_credits: 0, confirm: true, reason }),
  });
  expect(calls[2]).toMatchObject({
    method: "PATCH",
    url: `/api/control/team/members/${encoded}`,
    body: JSON.stringify({ is_active: false, confirm: true, reason }),
  });
  clearAdminCsrfToken();
  await expect(
    updateRegistrationBonusSettings({ bonus_credits: 0 }, reason, key),
  ).rejects.toThrow();
  expect(fetchMock).toHaveBeenCalledTimes(3);
});

it("删除操作区分空响应、丢弃 JSON 与管理确认表单", async () => {
  fetchMock
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }));
  await expect(deleteProject(id)).resolves.toBeUndefined();
  await expect(deleteStudioSavedScript(id)).rejects.toThrow();
  await expect(
    deleteAnnouncement({ id, reason, idempotencyKey: key }),
  ).resolves.toEqual(result);
  const calls = requests();
  expect(calls.map(({ method }) => method)).toEqual([
    "DELETE",
    "DELETE",
    "DELETE",
  ]);
  expect(calls[2]).toMatchObject({
    url: `/api/control/announcements/${encoded}`,
    credentials: "include",
    headers: { "x-admin-csrf": csrf, "idempotency-key": key },
    body: JSON.stringify({ confirm: true, reason }),
  });
});

it("管理读取区分旧版默认动词与显式 GET，绑定保留参数约束", async () => {
  await getCustomerPricing();
  await getFailureRateAlerts();
  expect(requests().map(({ method }) => method)).toEqual([undefined, "GET"]);
  expectTypeOf<Parameters<typeof getStudioDraft>>().toEqualTypeOf<
    [kind: "copy" | "oral" | "replica" | "publishing"]
  >();
  expectTypeOf<Parameters<typeof suspendCustomer>>().toEqualTypeOf<
    [id: string, reason: string, key: string]
  >();
  expectTypeOf<Parameters<typeof suspendActivationCode>>().toEqualTypeOf<
    [id: string, reason: string, key?: string]
  >();
  expectTypeOf<ReturnType<typeof getFailureRateAlerts>>().toEqualTypeOf<
    Promise<components["schemas"]["FailureRateReport"]>
  >();
});

it("旧链接保留自由文本，当前客户筛选保留空值、零值与分流条件", async () => {
  await listCustomers({
    username_filter: "甲 乙",
    sort: "activated",
    attention: "",
    balanceMin: 0,
    ownerUserId: "none",
  });
  await listDevices({ status: "legacy", attention: "offline", limit: 0 });
  await listAdminRechargeOrders({ userId: id, orderNo: "A+1", status: "old" });
  await listAdminRechargeOrders({ userId: id, limit: 0 });
  await listAdminWalletTransactions({ userId: id, type: "unknown", offset: 0 });
  expect(requests().map(({ url }) => url)).toEqual([
    "/api/control/customers?username=%E7%94%B2+%E4%B9%99&balance_min=0&owner_user_id=none",
    "/api/control/devices?status=legacy&attention=offline&limit=0",
    "/api/control/recharge-orders?limit=50&offset=0&order_no=A%2B1&status=old&user_id=a%2Fb+%3F%23%25",
    `/api/control/customers/${encoded}/recharge-orders?limit=0&offset=0&user_id=a%2Fb+%3F%23%25`,
    `/api/control/customers/${encoded}/wallet-transactions?limit=50&offset=0&user_id=a%2Fb+%3F%23%25&type=unknown`,
  ]);
});

it("旧版批次、导入和复刻响应保留缺失字段，报价与发起按原金额和幂等键发送", async () => {
  const page = { items: [], nextCursor: null };
  const oldTask = { taskId: "legacy", status: "FAILED", error: null };
  const quote = { totalCredits: 0, quoteToken: "mock-quote" };
  const input = {
    platform: "douyin",
    videoId: id,
    characterVersionId: "v1",
    idempotencyKey: key,
  };
  fetchMock
    .mockResolvedValueOnce(Response.json(page))
    .mockResolvedValueOnce(Response.json(oldTask))
    .mockResolvedValueOnce(Response.json(quote))
    .mockResolvedValueOnce(
      Response.json({ ...result, replay: true }, { status: 202 }),
    )
    .mockResolvedValueOnce(Response.json({ ...page, total: 0 }));
  await expect(
    listGenerationBatches({ needsAttention: false, limit: 0 }),
  ).resolves.toEqual(page);
  await expect(
    createViralImportTask("douyin", id, "copy", key),
  ).resolves.toEqual(oldTask);
  await expect(quoteReplicaTotal(input)).resolves.toEqual(quote);
  await expect(
    initiateReplicaPipeline({
      ...input,
      totalQuoteToken: quote.quoteToken,
      maxTotalCredits: 0,
    }),
  ).resolves.toEqual({ ...result, replay: true });
  await expect(
    listReplicaPipelines({ projectId: id, cursor: "", limit: 0 }),
  ).resolves.toEqual({ ...page, total: 0 });
  expect(
    requests().map(({ url, body, headers }) => [
      url,
      body,
      headers["idempotency-key"],
    ]),
  ).toEqual([
    [
      "/api/generation-batches?needs_attention=false&limit=0",
      undefined,
      undefined,
    ],
    [
      "/api/viral/videos/import-tasks",
      JSON.stringify({ platform: "douyin", videoId: id, purpose: "copy" }),
      key,
    ],
    [
      "/api/viral/replica-total-quote",
      JSON.stringify({
        platform: "douyin",
        video_id: id,
        character_version_id: "v1",
        idempotency_key: key,
      }),
      undefined,
    ],
    [
      "/api/viral/replica-pipelines",
      JSON.stringify({
        platform: "douyin",
        video_id: id,
        character_version_id: "v1",
        idempotency_key: key,
        preprocess_acknowledged: true,
        total_quote_token: quote.quoteToken,
        max_total_credits: 0,
      }),
      key,
    ],
    [
      "/api/viral/replica-pipelines?limit=0&project_id=a%2Fb+%3F%23%25",
      undefined,
      undefined,
    ],
  ]);
});

it("子账号的无限额与全权限保留 null，旧版汇总零值不转换", async () => {
  const sub = {
    id: "sub",
    account_type: "SUB",
    monthly_quota_credits: null,
    quota_used_credits: 0,
    quota_remaining_credits: null,
    permissions: null,
  };
  fetchMock.mockResolvedValueOnce(
    Response.json({ sub_accounts: [sub], total_count: 1 }),
  );
  await expect(
    customerListSubAccounts({ kind: "session", token: mockWorkspaceSession }),
  ).resolves.toEqual([sub]);
  expect(requests()[0].headers.authorization).toBe(
    `Bearer ${mockWorkspaceSession}`,
  );
});

it("筛选和管理写入保持原有可选字段和金额类型", () => {
  expectTypeOf<
    components["schemas"]["ReplicaDetail"]
  >().toExtend<ReplicaPipelineStatus>();
  expectTypeOf<
    components["schemas"]["ReplicaPage"]
  >().toExtend<ReplicaPipelineListPage>();
  expectTypeOf<
    Parameters<typeof customerSetSubAccountQuota>[2]
  >().toEqualTypeOf<
    JsonBody<
      "/api/customer/sub-accounts/:id/quota",
      "put"
    >["monthly_quota_credits"]
  >();
  expectTypeOf<Parameters<typeof listGenerationBatches>[0]>().toEqualTypeOf<
    | {
        projectId?: string;
        createdByUserId?: string;
        status?:
          | "PENDING"
          | "QUEUED"
          | "NEEDS_ATTENTION"
          | "SUCCEEDED"
          | "COMPLETED_WITH_FAILURES";
        needsAttention?: boolean;
        limit?: number;
        cursor?: string;
      }
    | undefined
  >();
  expectTypeOf<CustomerListOptions["sort"]>().toEqualTypeOf<
    "activated" | "recharge" | "month_consumed" | "last_active" | undefined
  >();
  expectTypeOf<CustomerListOptions["balanceMin"]>().toEqualTypeOf<
    number | undefined
  >();
  expectTypeOf<AdjustmentWriteInput>().toEqualTypeOf<{
    sourceDocumentType: string;
    sourceDocumentRef: string;
    originalRechargeOrderNo?: string;
    credits: number;
    operationId?: string;
  }>();
  expectTypeOf<BillingReportExportInput>().toEqualTypeOf<{
    start_date: string;
    end_date: string;
  }>();
  expectTypeOf<
    Parameters<typeof initiateReplicaPipeline>[0]["maxTotalCredits"]
  >().toEqualTypeOf<number | undefined>();
  expectTypeOf<
    Awaited<ReturnType<typeof createViralImportTask>>["errorMessage"]
  >().toEqualTypeOf<string | null | undefined>();
});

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
  expectTypeOf<"/api/customer/device-pairings/:id/approve">().toExtend<
    EmptyItem<"post">
  >();
  expectTypeOf<"/api/customer/sub-accounts/:id/password">().not.toExtend<
    EmptyItem<"post">
  >();
  expectTypeOf<"/api/control/announcements/:id">().toExtend<
    ConfirmationPath<"delete">
  >();
  expectTypeOf<"/api/control/customers/:id/unit-price">().not.toExtend<
    ConfirmationPath<"post">
  >();
  expectTypeOf(customerApproveDevicePairing).parameters.toEqualTypeOf<
    [CustomerDeviceCredential, string]
  >();
  expectTypeOf(customerGetRechargeOrder).parameters.toEqualTypeOf<
    [CustomerSessionCredential, string]
  >();
  expectTypeOf(renewSoftwareLicense).parameters.toEqualTypeOf<
    [string, string, string]
  >();
});

it("设备审批和取消只携带设备凭据，取消丢弃旧版 JSON 回执", async () => {
  const device = { kind: "device" as const, token: encoded };
  await customerApproveDevicePairing(device, id);
  expect(await customerDismissDevicePairing(device, id)).toBeUndefined();
  const path = `/api/customer/device-pairings/${encoded}`;
  expect(
    requests().map(({ url, method, body }) => [url, method, body]),
  ).toEqual([
    [`${path}/approve`, "POST", undefined],
    [path, "DELETE", undefined],
  ]);
  for (const { headers } of requests()) {
    expect(headers.authorization).toBe(`Bearer ${encoded}`);
    expect(headers["x-customer-web"]).toBeUndefined();
    expect(headers["x-admin-csrf"]).toBeUndefined();
  }
});

it("客户账务保留旧套餐缺省与订单编号，管理写入独立携带确认和清空值", async () => {
  const credential = { kind: "session" as const, token: mockWorkspaceSession };
  fetchMock.mockResolvedValueOnce(Response.json({}));
  expect(await customerListRechargePackages(credential)).toEqual([]);
  await customerListWalletLedger(credential, {
    limit: 0,
    filters: { service: id },
  });
  await customerCreateRechargeOrder(credential, 100, {
    idempotencyKey: key,
    packageId: id,
  });
  await customerGetRechargeOrder(credential, id);
  await getFailureRateAlerts();
  await updateCustomerUnitPrice(id, null, reason, key);
  const calls = requests();
  expect(calls.map(({ url, method, body }) => [url, method, body])).toEqual([
    ["/api/customer/recharge-packages", "GET", undefined],
    [
      "/api/customer/wallet/ledger?limit=0&offset=0&service=a%2Fb+%3F%23%25",
      "GET",
      undefined,
    ],
    [
      "/api/customer/recharge-orders",
      "POST",
      JSON.stringify({ amount_fen: 100, package_id: id }),
    ],
    [`/api/customer/recharge-orders/${encoded}`, "GET", undefined],
    ["/api/control/alerts/failure-rate", "GET", undefined],
    [
      `/api/control/customers/${encoded}/unit-price`,
      "PUT",
      '{"confirm":true,"reason":"核对","unit_price_fen":null}',
    ],
  ]);
  for (const call of calls.slice(0, 4)) {
    expect(call.headers.authorization).toBe(`Bearer ${mockWorkspaceSession}`);
    expect(call.headers["x-admin-csrf"]).toBeUndefined();
  }
  expect(calls[2].headers["idempotency-key"]).toBe(key);
  expect(calls[4]).toMatchObject({ credentials: "include", headers: {} });
  expect(calls[5].headers).toEqual({
    "content-type": "application/json",
    "idempotency-key": key,
    "x-admin-csrf": csrf,
  });
});

it("固定负载下每轮请求次数相同", async () => {
  const credential = { kind: "session" as const, token: mockWorkspaceSession };
  await measureContracts(
    async () => {
      const before = fetchMock.mock.calls.length;
      for (let i = 0; i < 10; i++) {
        await getFailureRateAlerts();
        await createScriptVersion(id, script);
        await updateCustomerUnitPrice(id, null, reason, key);
        await suspendActivationCode(id, reason, key);
        await listActivationCodes({ search: "a b", include_archived: true });
        await listSupportTickets({ userId: id, offset: 0 });
        await customerGetProfile(credential);
        await customerUpdateProfile(credential, "昵称");
        await customerGetRechargeOrder(credential, id);
        await customerSendEmailBindCode(credential, "mock@example.test");
      }
      expect(fetchMock.mock.calls.length - before).toBe(100);
    },
    () => fetchMock.mock.calls.length,
  );
});
