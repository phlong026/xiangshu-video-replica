import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cancelSourceFrameTask,
  clearAdminCsrfToken,
  createScriptVersion,
  deleteStudioDraft,
  getStudioStats,
  listPersonIdentities,
  setAdminCsrfToken,
  setCustomerSessionToken,
  updateMaterial,
} from "./api";
import {
  AdminActivationError,
  approveDevicePairing,
  archiveActivationCode,
  downloadActivationCodeExport,
  listActivationCodes,
  listAdminAccountDiagnosisReports,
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

it("固定负载下每轮请求次数相同", async () => {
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
      }
      expect(fetchMock.mock.calls.length - before).toBe(60);
    },
    () => fetchMock.mock.calls.length,
  );
});
