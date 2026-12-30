import { expect, test } from "@playwright/test";

for (const [width, height] of [
  [390, 844],
  [1440, 900],
]) {
  test(`登录与注册表单的外框对齐，主按钮在首屏内 ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height });
    await page.route("**/api/**", (route) => route.fulfill({ json: {} }));
    for (const path of ["/login", "/register"]) {
      await page.goto(path);
      const submit = page.locator(".account-submit");
      await expect(submit).toBeVisible();
      await page.evaluate(() => document.fonts.ready);
      const button = await submit.boundingBox();
      expect(button.y + button.height).toBeLessThanOrEqual(height);
      for (const field of await page.locator(".account-field").all()) {
        const box = await field.boundingBox();
        expect(Math.abs(box.x - button.x)).toBeLessThan(1);
        expect(Math.abs(box.width - button.width)).toBeLessThan(1);
      }
    }
  });
}

test("窄屏页签完整可见，权限矩阵的勾选框与文字对齐", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    window.isTauri = true;
    window.__TAURI_INTERNALS__ = {
      invoke: async (command) => {
        if (command === "customer_load_credentials") {
          return {
            device_token: "device",
            session_token: "session",
            identity: { account_type: "MASTER" },
          };
        }
        if (command === "customer_device_instance_id") return "layout-fixture";
        if (command === "plugin:app|version") return "2.6.5";
        if (command === "list_local_publish_accounts") return [];
      },
    };
  });
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const account = {
      user_id: "layout-fixture",
      username: "layout_fixture",
      account_type: "MASTER",
      display_name: "验收账号",
      joined_at: "2026-10-12T00:00:00Z",
      device_slots_used: 1,
      device_slots_total: null,
      lease_expires_at: "2099-01-01T00:00:00Z",
    };
    let body = { items: [], total: 0 };
    if (path.endsWith("/profile") || path.endsWith("/heartbeat"))
      body = account;
    if (path.endsWith("/center-summary") || path.endsWith("/wallet")) {
      body = {
        ...account,
        available_credits: 100,
        reserved_credits: 0,
        total_consumed_credits: 0,
        total_returned_credits: 0,
        active_tokens: 0,
      };
    }
    if (path.endsWith("/wallet/ledger")) {
      body = {
        ...body,
        counts: { total: 0, pending: 0, completed: 0, refunded: 0, posted: 0 },
      };
    }
    if (path.endsWith("/wallet/consumption-by-business")) {
      body = { ...body, days: 30, total_credits: 0 };
    }
    if (path.endsWith("/pricing")) {
      body = { ...body, configured: false, prices: [], config: {} };
    }
    if (path.endsWith("/devices")) {
      body = { slots: [], history: [], pending_pairings: [] };
    }
    if (
      path.endsWith("/projects") ||
      path.endsWith("/publish/browser/accounts")
    ) {
      body = [];
    }
    if (path.endsWith("/sub-accounts")) {
      body = {
        sub_accounts: [
          {
            id: "editor",
            username: "editor",
            display_name: "剪辑组",
            is_active: true,
            has_password: true,
            monthly_quota_credits: 100,
            quota_used_credits: 20,
            quota_remaining_credits: 80,
            permissions: null,
          },
        ],
        total_count: 1,
      };
    }
    return route.fulfill({ json: body });
  });
  await page.goto("/#studio/profile");
  await page.getByRole("button", { name: "跳过", exact: true }).click();
  const tabs = page.getByRole("tab");
  await expect(tabs).toHaveCount(8);
  await page.evaluate(() => document.fonts.ready);
  for (const tab of await tabs.all()) {
    const box = await tab.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(390);
  }
  await page.getByRole("tab", { name: "子账号管理" }).click();
  await page.getByRole("button", { name: "设置权限" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  const checkbox = dialog.getByRole("checkbox").first();
  const box = await checkbox.boundingBox();
  expect(box.width).toBeLessThanOrEqual(20);
  await checkbox.uncheck();
  await expect(checkbox).not.toBeChecked();
  await expect(dialog.getByRole("button", { name: "取消" })).toBeEnabled();
});
