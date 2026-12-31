import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CompanyPage } from "./CompanyPage";
import type { CompanySession } from "./companyApi";

const member = {
  id: "member",
  display_name: "员工一号",
  username: "alice",
  member_type: "EMPLOYEE",
  is_active: true,
  businesses: ["video"],
  allow_api_keys: false,
  allow_publish_accounts: false,
  monthly_quota_credits: 10,
  charged_credits: 3,
  pending_count: 1,
} as const;
const session: CompanySession = {
  csrf_token: crypto.randomUUID(),
  user_id: "manager",
  tenant: {
    id: "t",
    slug: "acme",
    name: "甲公司",
    status: "ACTIVE",
    primary_color: null,
    version: 1,
    logo_url: null,
    login_title: null,
    login_description: null,
    valid_until: "2027-01-01T00:00:00Z",
    renewal_requested_at: null,
    balance_credits: 12,
    reserved_credits: 5,
    charged_credits: 3,
    paid_fen: 235,
    refunded_credits: 0,
    pending_count: 1,
    pending_payment_count: 0,
    pending_refund_count: 0,
    reconciliation_count: 0,
  },
  members: [
    { ...member, businesses: [...member.businesses] },
    {
      ...member,
      id: "manager",
      username: "admin",
      member_type: "ADMIN",
      businesses: [],
    },
  ],
  recent_charges: [],
  businesses: { video: "视频生成", analysis: "视频拆解" },
};
function reply(body: object, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}
function setup() {
  const api = vi.fn().mockResolvedValue(reply(session));
  vi.stubGlobal("fetch", api);
  return api;
}
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}
function click(label: string) {
  fireEvent.click(screen.getByRole("button", { name: label }));
}
function save() {
  fill("操作原因", "开通流程核验");
  click("保存");
}

it("公司入口拒绝员工会话，不读取平台接口，退出后清除公司数据", async () => {
  const api = setup();
  api
    .mockResolvedValueOnce(reply({}, 401))
    .mockResolvedValueOnce(
      reply({ detail: { message: "公司管理账号或密码错误，或已停用。" } }, 401),
    );
  render(<CompanyPage />);
  await screen.findByText("公司管理员登录");
  fill("管理员账号", "alice");
  fill("密码", "not-a-real-password");
  click("登录公司管理");
  await screen.findByText("公司管理账号或密码错误，或已停用。");
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  fill("管理员账号", "admin");
  fill("密码", "not-a-real-password");
  click("登录公司管理");
  await screen.findByText("公司成员");
  expect(screen.getByRole("link", { name: "进入创作端" })).toHaveAttribute(
    "href",
    "/login?company=acme",
  );
  click("退出管理");
  await screen.findByText("公司管理员登录");
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  expect(
    api.mock.calls.every(
      ([path, init]) =>
        path === "/api/company/session" &&
        init.headers["X-Company-Web"] === "1",
    ),
  ).toBe(true);
  expect(api.mock.calls[3][1]).toMatchObject({
    method: "DELETE",
    headers: { "X-Company-CSRF": session.csrf_token },
  });
});

it("首次消费前给出提示，结算后可展开核对本公司最近十笔流水", async () => {
  const api = setup();
  render(<CompanyPage />);
  fireEvent.click(await screen.findByText("最近 10 笔创作消费"));
  expect(screen.getByText(/暂无消费记录/)).toBeVisible();
  api.mockResolvedValueOnce(
    reply({
      ...session,
      recent_charges: Array.from({ length: 11 }, (_, i) => ({
        operation_id: `test-id-${i + 1}`,
        completed_at: "2026-12-30T23:23:45Z",
        service: "视频生成",
        display_name: "员工一号",
        charged_credits: 3,
        cost: "不显示内部成本",
      })),
    }),
  );
  click("刷新");
  fireEvent.click(await screen.findByText("最近 10 笔创作消费"));
  expect(screen.getAllByText("视频生成 · 员工一号")).toHaveLength(10);
  expect(screen.getAllByText(/07:23:45/)[0]).toBeVisible();
  expect(screen.getAllByText("3 积分")[0]).toBeVisible();
  expect(screen.getByText("流水号 test-id-1")).toBeVisible();
  expect(screen.queryByText("流水号 test-id-11")).not.toBeInTheDocument();
  expect(screen.queryByText("不显示内部成本")).not.toBeInTheDocument();
  click("退出管理");
  await screen.findByText("公司管理员登录");
  expect(screen.queryByText("流水号 test-id-1")).not.toBeInTheDocument();
});

it("到期只显示钱包和续期申请，申请不代替已续费", async () => {
  const api = setup();
  api.mockResolvedValue(
    reply({ ...session, tenant: { ...session.tenant, status: "EXPIRED" } }),
  );
  render(<CompanyPage />);
  await screen.findByText("申请续期");
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  expect(screen.queryByText("累计实付")).not.toBeInTheDocument();
  expect(screen.queryByText("最近 10 笔创作消费")).not.toBeInTheDocument();
  expect(screen.queryByText("品牌设置")).not.toBeInTheDocument();
  click("申请续期");
  fill("操作原因", "续期一年");
  click("提交申请");
  await screen.findByText("续期申请已提交，请等待平台核单。");
  expect(api.mock.calls[1][0]).toBe("/api/company/renewal-request");
  expect(api.mock.calls[1][1].headers["Idempotency-Key"]).toBeTruthy();
  expect(JSON.parse(api.mock.calls[1][1].body)).toEqual({
    confirm: true,
    reason: "续期一年",
  });
});

it("默认不授予权限，0 额度保留，错误重试复用请求号", async () => {
  const api = setup();
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("开通员工");
  fill("姓名", "新员工");
  fill("员工账号", "newuser");
  fill("初始密码", "not-a-real-password");
  fill("每月积分上限", "0");
  api.mockResolvedValueOnce(reply({ detail: { message: "稍后重试" } }, 503));
  save();
  await screen.findByText("稍后重试");
  click("保存");
  await screen.findByText("更改已保存。");
  const [url, init] = api.mock.calls[1];
  expect(url).toBe("/api/company/members");
  expect(init.headers["Idempotency-Key"]).toBe(
    api.mock.calls[2][1].headers["Idempotency-Key"],
  );
  expect(init.headers["X-Company-CSRF"]).toBe(session.csrf_token);
  expect(JSON.parse(init.body)).toMatchObject({
    businesses: [],
    allow_api_keys: false,
    allow_publish_accounts: false,
    monthly_quota_credits: 0,
  });
});

it("更新成员携带全部授权，不能自停，员工可停用", async () => {
  const api = setup();
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("编辑 admin");
  expect(screen.queryByLabelText("启用账号")).not.toBeInTheDocument();
  click("取消");
  click("编辑 alice");
  fireEvent.click(screen.getByLabelText("启用账号"));
  fireEvent.click(screen.getByLabelText("视频拆解"));
  fireEvent.click(screen.getByLabelText("我已知晓该操作的影响"));
  save();
  await screen.findByText("更改已保存。");
  expect(api.mock.calls[1][0]).toBe("/api/company/members/member");
  expect(JSON.parse(api.mock.calls[1][1].body)).toMatchObject({
    is_active: false,
    businesses: ["video", "analysis"],
    monthly_quota_credits: 10,
  });
});

it("更新名称时不清除原图，切换会话后关闭旧管理页", async () => {
  const api = setup();
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("品牌设置");
  fill("公司名称", "改名");
  api.mockResolvedValueOnce(
    reply({ detail: { code: "COMPANY_CSRF_INVALID" } }, 403),
  );
  save();
  await waitFor(() => expect(screen.getByText("公司管理员登录")).toBeVisible());
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  const [path, init] = api.mock.calls[1];
  expect(path).toBe("/api/company/brand");
  expect(JSON.parse(init.body)).not.toHaveProperty("logo_png");
  expect(JSON.parse(init.body).name).toBe("改名");
});

it("不同短码的管理入口不会自动展示旧公司数据", async () => {
  window.history.replaceState(null, "", "/admin/?companyAdmin=1&company=other");
  setup();
  try {
    render(<CompanyPage />);
    await screen.findByText("公司入口已切换，请重新登录。");
    expect(screen.queryByText("甲公司")).not.toBeInTheDocument();
    expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  } finally {
    window.history.replaceState(null, "", "/");
  }
});

const firstPage = {
  items: [
    {
      operation_id: "first-charge",
      completed_at: "2026-12-30T23:23:45Z",
      display_name: member.display_name,
      service: "视频生成",
      charged_credits: 3,
    },
  ],
  total_count: 21,
  total_credits: 63,
  limit: 20,
  offset: 0,
};
function csvFile() {
  return new Response("流水号,积分\nfirst-charge,3", {
    headers: { "Content-Type": "text/csv; charset=utf-8" },
  });
}

it("公司账单翻页，成员筛选回到首页，按当前范围完整导出 CSV", async () => {
  const api = setup();
  const save = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => {});
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
  api
    .mockResolvedValueOnce(reply(session))
    .mockResolvedValueOnce(reply(firstPage))
    .mockResolvedValueOnce(
      reply({
        ...firstPage,
        items: [{ ...firstPage.items[0], operation_id: "charge-21" }],
        offset: 20,
      }),
    )
    .mockResolvedValueOnce(csvFile())
    .mockResolvedValueOnce(
      reply({ ...firstPage, total_count: 1, total_credits: 3 }),
    )
    .mockResolvedValueOnce(csvFile());
  render(<CompanyPage />);
  expect(await screen.findByText(/本人首次创作前/)).toBeVisible();
  click("全部消费明细");
  expect(await screen.findByText("累计消耗 63 积分")).toBeVisible();
  click("下一页");
  expect(await screen.findByText("流水号 charge-21")).toBeVisible();
  expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
  click("导出全公司 CSV");
  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  fill("按成员筛选", member.id);
  expect(await screen.findByText("累计消耗 3 积分")).toBeVisible();
  expect(screen.queryByText("流水号 charge-21")).not.toBeInTheDocument();
  click("导出成员 CSV");
  await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
  expect(api.mock.calls.slice(1).map(([path]) => path)).toEqual([
    "/api/company/charges?limit=20&offset=0",
    "/api/company/charges?limit=20&offset=20",
    "/api/company/charges.csv",
    "/api/company/charges?user_id=member&limit=20&offset=0",
    "/api/company/charges.csv?user_id=member",
  ]);
  for (const [, init] of api.mock.calls.slice(1))
    expect(init).toMatchObject({
      credentials: "same-origin",
      cache: "no-store",
      headers: { "X-Company-Web": "1", "X-Company-CSRF": session.csrf_token },
    });
  click("收起明细");
  expect(screen.queryByText("流水号 first-charge")).not.toBeInTheDocument();
});

it("公司授权到期后，不保留报表和成员", async () => {
  setup()
    .mockResolvedValueOnce(reply(session))
    .mockResolvedValueOnce(reply(firstPage))
    .mockResolvedValueOnce(reply({ detail: { code: "COMPANY_EXPIRED" } }, 403));
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("全部消费明细");
  await screen.findByText("流水号 first-charge");
  click("下一页");
  await screen.findByText("公司管理员登录");
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
  expect(screen.queryByText("流水号 first-charge")).not.toBeInTheDocument();
});

it("公司退出后即使导出请求迟到也不触发下载", async () => {
  const api = setup();
  const save = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => {});
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  api
    .mockResolvedValueOnce(reply(session))
    .mockResolvedValueOnce(reply(firstPage))
    .mockReturnValueOnce(pending);
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("全部消费明细");
  await screen.findByText("流水号 first-charge");
  click("导出全公司 CSV");
  click("退出管理");
  await screen.findByText("公司管理员登录");
  expect(api.mock.calls[2][1].signal.aborted).toBe(true);
  await act(async () => {
    finish(csvFile());
    await pending;
  });
  expect(save).not.toHaveBeenCalled();
});

it("另一标签页切换公司会立即清除旧明细", async () => {
  let notify!: () => void;
  vi.stubGlobal(
    "BroadcastChannel",
    class {
      set onmessage(callback: () => void) {
        notify = callback;
      }
      close() {}
    },
  );
  setup()
    .mockResolvedValueOnce(reply(session))
    .mockResolvedValueOnce(reply(firstPage));
  render(<CompanyPage />);
  await screen.findByText("公司成员");
  click("全部消费明细");
  await screen.findByText("流水号 first-charge");
  act(() => notify());
  await screen.findByText("公司会话已切换，请重新登录。");
  expect(screen.queryByText("流水号 first-charge")).not.toBeInTheDocument();
  expect(screen.queryByText("公司成员")).not.toBeInTheDocument();
});
