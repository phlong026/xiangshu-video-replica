import { webcrypto } from "node:crypto";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  attachCustomerSessionToken,
  CUSTOMER_SESSION_REPLACED_EVENT,
  downloadVideoToFile,
  getAssetDownloadUrl,
} from "./api";
import { customerCredentialStore } from "./customer/useCustomerSession";
import { RootApp } from "./RootApp";
import { readPageCache, writePageCache } from "./studio/pageCache";

function company(slug: string, name: string) {
  return {
    slug,
    name,
    version: 4,
    logo_url: `/api/branding/${slug}/logo?v=4`,
    primary_color: "#3d72c9",
    login_title: `欢迎来到${name}`,
    login_description: `${name}创作平台`,
  };
}

const first = company("first", "甲公司");
const second = company("second", "乙公司");
const response = (data: unknown) => Response.json(data);
const sessionHandle = "web-session:demo";

function installApi(lookup: (path: string) => Response | Promise<Response>) {
  const mock = vi.fn(async (url: string, _init: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/customer/browser-session")
      return response({ device_token: null, session_token: null });
    if (path === "/api/customer/login")
      return response({
        username: "demo",
        user_id: "123",
        session_token: sessionHandle,
        device_token: ["web-device", "demo"].join(":"),
      });
    if (path === "/api/customer/sessions/logout")
      return new Response(null, { status: 204 });
    if (path.includes("/branding")) return lookup(path);
    if (path === "/api/customer/profile")
      return response({
        user_id: "123",
        username: "demo",
        display_name: "用户",
      });
    return response([]);
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}

async function submit() {
  await screen.findByRole("heading", { name: "登录账号" });
  fireEvent.change(screen.getByLabelText("用户名"), {
    target: { value: "demo" },
  });
  fireEvent.change(screen.getByLabelText("密码"), {
    target: { value: "dummy" },
  });
  fireEvent.click(screen.getByRole("button", { name: "登录" }));
}

describe("企业品牌和身份隔离", () => {
  beforeEach(() => {
    vi.stubGlobal("crypto", webcrypto);
    window.history.replaceState(null, "", "/login?company=first");
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });
  it("匿名品牌仅取白名单", async () => {
    const fetchMock = installApi(() => response(first));
    render(<RootApp />);
    await screen.findByRole("heading", { name: "登录账号" });
    // 标题先于品牌请求的 effect 显示。待公司标志出现后，再核对完整请求集。
    expect(
      await screen.findByRole("img", { name: first.name }),
    ).toHaveAttribute("src", `http://127.0.0.1:8000${first.logo_url}`);
    expect(
      fetchMock.mock.calls.map(([url]) => new URL(url).pathname).sort(),
    ).toEqual(["/api/branding/first", "/api/customer/browser-session"]);
    const request = fetchMock.mock.calls.find(([url]) =>
      url.endsWith("/api/branding/first"),
    )?.[1];
    expect(request).toMatchObject({ credentials: "omit", cache: "no-store" });
    expect(new Headers(request?.headers).has("Authorization")).toBe(false);
    expect(screen.getByText(first.login_title)).toBeVisible();
    expect(screen.getByText(first.login_description)).toBeVisible();
    expect(document.title).toContain(first.name);
    expect(document.querySelector('link[rel="icon"]')).toHaveAttribute(
      "href",
      `http://127.0.0.1:8000${first.logo_url}`,
    );
    fireEvent.click(screen.getByRole("button", { name: "忘记密码？" }));
    expect(window.location.search).toBe("?company=first");
    expect(screen.getByRole("heading", { name: "找回密码" })).toBeVisible();
    expect(screen.getByRole("img", { name: first.name })).toBeVisible();
    fireEvent.click(screen.getAllByRole("button", { name: "返回登录" })[0]);
    fireEvent.click(screen.getByRole("button", { name: "去注册" }));
    expect(window.location.search).toBe("?company=first");
    expect(screen.getByRole("img", { name: first.name })).toBeVisible();
  });
  it("错公司确认后进入工作台", async () => {
    const fetchMock = installApi((path) =>
      response(path === "/api/customer/branding" ? second : first),
    );
    render(<RootApp />);
    await submit();
    const next = await screen.findByRole("button", { name: "进入乙公司" });
    expect(
      fetchMock.mock.calls.some(([url]) =>
        url.endsWith("/api/customer/profile"),
      ),
    ).toBe(false);
    const headers = new Headers(
      fetchMock.mock.calls.find(([url]) =>
        url.endsWith("/api/customer/branding"),
      )?.[1].headers,
    );
    expect(headers.get("Authorization")).toBe(`Bearer ${sessionHandle}`);
    expect(headers.get("X-Customer-Web")).toBe("1");
    fireEvent.click(next);
    expect(await screen.findByRole("img", { name: second.name })).toBeVisible();
    expect(screen.queryByRole("img", { name: first.name })).toBeNull();
    expect(document.title).toContain(second.name);
    writePageCache("123", { title: "私有任务" });
    act(() => {
      window.dispatchEvent(new Event(CUSTOMER_SESSION_REPLACED_EVENT));
    });
    expect(await screen.findByText("本设备已下线")).toBeVisible();
    expect(readPageCache("123")).toBeUndefined();
    expect(document.title).not.toContain(second.name);
    expect(
      document.documentElement.style.getPropertyValue("--brand-primary"),
    ).toBe("");
  });
  it("浏览器回退换公司并忽略迟到的旧响应", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    const fetchMock = installApi((path) =>
      path.endsWith("/first") ? pending : response(second),
    );
    render(<RootApp />);
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/first"))).toBe(
        true,
      ),
    );
    act(() => {
      window.history.replaceState(null, "", "/login?company=second");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(await screen.findByRole("img", { name: second.name })).toBeVisible();
    expect(
      fetchMock.mock.calls.find(([url]) => url.endsWith("/first"))?.[1].signal
        ?.aborted,
    ).toBe(true);
    await act(async () => {
      finish(response(first));
      await pending;
    });
    expect(screen.getByRole("img", { name: second.name })).toBeVisible();
    expect(document.title).toContain(second.name);
    fireEvent.error(screen.getByRole("img", { name: second.name }));
    expect(
      screen.getByRole("img", { name: second.name }).getAttribute("src"),
    ).not.toContain("logo?v");
  });
  it("无效短码、错误归属和外链不加载其他公司的标志", async () => {
    window.history.replaceState(null, "", "/login?company=..%2Fabc");
    const request = installApi((path) =>
      response(
        path.endsWith("/first")
          ? second
          : {
              ...second,
              logo_url: "https://example.invalid/track",
              primary_color: "url(data:invalid)",
            },
      ),
    );
    render(<RootApp />);
    expect(await screen.findByRole("img", { name: "众墅之家" })).toBeVisible();
    expect(request.mock.calls.some(([url]) => url.includes("/branding/"))).toBe(
      false,
    );
    for (const slug of ["first", "second"]) {
      await act(async () => {
        window.history.replaceState(null, "", `/login?company=${slug}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
      if (slug === "first")
        expect(screen.queryByRole("img", { name: second.name })).toBeNull();
    }
    const logo = await screen.findByRole("img", { name: second.name });
    expect(logo.getAttribute("src")).not.toContain("example.invalid");
    expect(
      document.documentElement.style.getPropertyValue("--brand-primary"),
    ).toBe("");
  });
  it("其他标签换号使 CSRF 失效时终止进入工作区", async () => {
    window.history.replaceState(null, "", "/login");
    const mock = installApi(() =>
      Response.json(
        {
          detail: { code: "BROWSER_CSRF_INVALID", message: "登录信息已更新" },
        },
        { status: 403 },
      ),
    );
    render(<RootApp />);
    await screen.findByRole("heading", { name: "登录账号" });
    expect(screen.queryByLabelText("记住密码")).toBeNull();
    await submit();
    expect(await screen.findByText("登录已过期")).toBeVisible();
    expect(
      mock.mock.calls.some(([url]) => url.endsWith("/api/customer/profile")),
    ).toBe(false);
  });
  it("带短码但离线无法核实归属可退出，不提前加载业务", async () => {
    const mock = installApi((path) => {
      if (path === "/api/customer/branding") throw new TypeError("offline");
      return response(first);
    });
    render(<RootApp />);
    await submit();
    expect(
      await screen.findByRole("button", { name: "重新核实" }),
    ).toBeVisible();
    expect(
      mock.mock.calls.some(([url]) => url.endsWith("/api/customer/profile")),
    ).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "退出登录" }));
    expect(await screen.findByRole("img", { name: "众墅之家" })).toBeVisible();
    expect(window.location.search).toBe("");
  });
  it("换号期间取回的下载地址不能触发保存", async () => {
    const request = vi.fn();
    vi.stubGlobal("fetch", request);
    const logout = attachCustomerSessionToken("old");
    const pending = downloadVideoToFile(
      async () => "https://example.invalid/private",
      "demo.mp4",
    );
    logout();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(request).not.toHaveBeenCalled();
  });
  it("会话切换后旧授权失效", async () => {
    let resume!: (r: Response) => void;
    const prior = new Promise<Response>((resolve) => {
      resume = resolve;
    });
    const mock = vi
      .fn()
      .mockReturnValueOnce(prior)
      .mockResolvedValue(response({ url: "https://example.invalid/new" }));
    vi.stubGlobal("fetch", mock);
    const detach = attachCustomerSessionToken("old");
    const previous = getAssetDownloadUrl("123");
    detach();
    const stop = attachCustomerSessionToken("new");
    try {
      resume(response({ url: "https://example.invalid/old" }));
      await expect(previous).rejects.toThrow();
      await expect(getAssetDownloadUrl("123")).resolves.toEqual({
        url: "https://example.invalid/new",
      });
      expect(mock).toHaveBeenCalledTimes(2);
    } finally {
      stop();
    }
  });
  it.each([
    ["MacIntel", "macOS", "macos"],
    ["Win32", "Windows NT", "windows"],
    ["Linux x86_64", "Linux", "linux"],
  ])("仅桌面壳按 %s 上报实际系统", (platform, userAgent, expected) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(userAgent);
    expect(customerCredentialStore().devicePlatform()).toBe("browser");
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    expect(customerCredentialStore().devicePlatform()).toBe(expected);
  });
});
