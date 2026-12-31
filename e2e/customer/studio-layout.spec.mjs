import { expect, test } from "@playwright/test";

// 开发预览入口提供同一组人物、任务和分镜，检查布局无需生成或付费。
async function openStudio(page, route, width) {
  await page.setViewportSize({ width, height: 900 });
  await page.goto(`/review/v1.4#studio/${route}`);
  await expect(page.locator(".studio-stage")).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

async function expectFits(locator) {
  const overflow = await locator.evaluate(
    (element) => element.scrollWidth - element.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
}

for (const width of [390, 1024, 1440]) {
  test(`工作区顶栏与页面正文分开排列，${width}px`, async ({ page }) => {
    await openStudio(page, "people", width);
    const bar = await page.locator(".studio-topbar").boundingBox();
    const title = await page
      .getByRole("heading", { name: "人物库" })
      .boundingBox();
    expect(title.y).toBeGreaterThanOrEqual(bar.y + bar.height);
    await page.getByRole("button", { name: "查看人物" }).first().click();
    await expect(page.locator(".studio-route-person-ip")).toBeVisible();
  });
}

test("手机工作台推荐卡保留完整操作文字", async ({ page }) => {
  await openStudio(page, "workbench", 390);
  const action = page.getByRole("button", { name: /^一键复刻：/ }).first();
  await expect(action).toBeVisible();
  await expect(action).toHaveText("一键复刻");
  await expectFits(action);
});

test("320px 工作台的收藏、播放按钮和视频标题互不遮挡", async ({ page }) => {
  await openStudio(page, "workbench", 320);
  const card = page.locator(".studio-home-viral-grid .viral-card").first();
  await card.locator(".viral-card-cover-trigger").hover({
    position: { x: 6, y: 90 },
  });
  const play = await card.locator(".viral-card-playbtn").boundingBox();
  const star = await card.locator(".viral-card-favorite").boundingBox();
  const title = await card.locator(".viral-card-title").boundingBox();
  expect(play.y + play.height).toBeLessThanOrEqual(title.y);
  expect(play.x + play.width).toBeLessThanOrEqual(star.x);
  expect(star.y + star.height).toBeLessThanOrEqual(title.y);
});

test("360px 发布封面展开和收起时操作均在内沿", async ({ page }) => {
  await openStudio(page, "publishing", 360);
  const row = page.locator(".content-publish-cover-row");
  await row.getByRole("button", { name: "更换封面" }).click();
  await expect(page.locator("#publish-cover-options")).toBeVisible();
  await expectFits(row);
  await row.getByRole("button", { name: "收起封面设置" }).click();
  await expect(page.locator("#publish-cover-options")).toBeHidden();
  await expectFits(row);
});

test("320px 账户资料的用户名标签保持一行", async ({ page }) => {
  await openStudio(page, "profile", 320);
  const label = page.getByText("用户名", { exact: true });
  await expect(label).toBeVisible();
  const lines = await label.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    return range.getClientRects().length;
  });
  expect(lines).toBe(1);
});

for (const [route, group] of [
  ["copy", ".creation-copy > .studio-tabs"],
  ["replica", ".creation-prompt-output .creation-upload-row"],
  ["person-ip", ".ip-layout"],
  ["profile", ".studio-profile-grid .studio-details"],
  ["publishing", ".content-publish-cover-row"],
  ["task-detail", ".studio-recreate"],
]) {
  test(`320px ${route} 的内容不超出面板内沿`, async ({ page }) => {
    await openStudio(page, route, 320);
    const rows = page.locator(group);
    await expect(rows.first()).toBeVisible();
    for (const row of await rows.all()) await expectFits(row);
  });
}

test("手机导航打开时焦点留在菜单内，关闭时回到入口", async ({ page }) => {
  await openStudio(page, "workbench", 390);
  const toggle = page.getByRole("button", { name: "展开导航" });
  const sidebar = page.locator(".studio-sidebar");
  const close = sidebar.getByRole("button", { name: "关闭导航", exact: true });
  await page.keyboard.press("Tab");
  await expect(toggle).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(close).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(sidebar.locator(".studio-account-entry")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(close).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(sidebar.locator(".studio-brand")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(sidebar).toBeHidden();
  await expect(toggle).toBeFocused();
  await toggle.click();
  await close.click();
  await expect(sidebar).toBeHidden();
  await expect(toggle).toBeFocused();
});

test("窄屏任务卡的进度条保持在状态列内", async ({ page }) => {
  await openStudio(page, "tasks", 320);
  const stage = page.getByRole("progressbar", { name: "第 3/5 步" });
  await expect(stage).toBeVisible();
  await expectFits(page.locator(".studio-status-cell").filter({ has: stage }));
  await expectFits(page.locator(".studio-table-wrap"));
});

test("短屏导航重开时焦点可见，切到桌面后不保留遮罩", async ({ page }) => {
  await openStudio(page, "workbench", 390);
  await page.setViewportSize({ width: 390, height: 568 });
  const toggle = page.getByRole("button", { name: "展开导航" });
  const sidebar = page.locator(".studio-sidebar");
  await toggle.click();
  await page.keyboard.press("Shift+Tab");
  await expect(sidebar.locator(".studio-account-entry")).toBeInViewport();
  await page.keyboard.press("Escape");
  await expect(sidebar).toBeHidden();
  await page.keyboard.press("Enter");
  const close = sidebar.getByRole("button", { name: "关闭导航", exact: true });
  await expect(close).toBeFocused();
  await expect(close).toBeInViewport({ ratio: 1 });
  await page.setViewportSize({ width: 801, height: 568 });
  await expect(page.locator(".studio-menu-backdrop")).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 568 });
  await expect(sidebar).toBeHidden();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
});

test("分镜表可独立滚动，手机页面和创作导航不会横向溢出", async ({ page }) => {
  await openStudio(page, "replica", 390);
  await page.getByText("展开编辑完整分镜").click();
  const table = page.locator(".shot-table-wrap");
  await expect(table).toBeVisible();
  const scrollLeft = await table.evaluate((element) => {
    element.scrollLeft = element.scrollWidth;
    return element.scrollLeft;
  });
  expect(scrollLeft).toBeGreaterThan(0);
  await expectFits(page.locator("html"));
  await expectFits(page.locator(".studio-creation-nav .studio-tabs"));
  await page.getByRole("tab", { name: "数字人口播", exact: true }).click();
  await expect(page.locator(".studio-route-oral")).toBeVisible();
});

test("手机能直接查看任务结果并返回列表", async ({ page }) => {
  await openStudio(page, "tasks", 390);
  await expectFits(page.locator(".studio-table-wrap"));
  await expectFits(page.locator(".studio-filter-bar .studio-tabs"));
  await page.getByRole("button", { name: "查看结果" }).first().click();
  await expect(
    page.getByRole("heading", { name: "任务详情与结果" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "返回任务中心" }).click();
  await expect(page.locator(".studio-tasks-page")).toBeVisible();
});

test("手机人物档案的四个页签始终在可视区内", async ({ page }) => {
  await openStudio(page, "person-ip", 390);
  await expectFits(page.locator(".person-page .studio-tabs"));
  await page.getByRole("tab", { name: "声音档案", exact: true }).click();
  await expect(page.locator(".studio-route-person-voices")).toBeVisible();
});

test("360px 创作页可完整显示操作栏和字幕选项", async ({ page }) => {
  await openStudio(page, "video", 360);
  const generate = page.getByRole("button", { name: "生成视频", exact: true });
  const draft = page.getByRole("button", { name: "保存草稿", exact: true });
  await expectFits(generate);
  const generateBox = await generate.boundingBox();
  const draftBox = await draft.boundingBox();
  expect(generateBox.width).toBeGreaterThanOrEqual(96);
  expect(generateBox.y).toEqual(draftBox.y);
  await page.getByRole("tab", { name: "数字人口播", exact: true }).click();
  await expect(page.locator(".creation-style-controls")).toBeVisible();
  await expectFits(page.locator(".creation-style-controls"));
  const style = page.getByText("标准口播", { exact: true });
  await expect(style).toBeVisible();
  expect((await style.boundingBox()).height).toBeLessThan(36);
});

test("创作导航和内容边界在各模式间保持对齐", async ({ page }) => {
  await openStudio(page, "long-replica", 1440);
  const tabs = page.locator(".studio-creation-nav .studio-tabs");
  const origin = await tabs.boundingBox();
  const dropzone = await page.locator(".long-replica-dropzone").boundingBox();
  expect(Math.abs(dropzone.x - origin.x)).toBeLessThanOrEqual(1);
  for (const name of ["AI 视频", "数字人口播", "<30s 视频拆解"]) {
    await page.getByRole("tab", { name, exact: true }).click();
    await expect(page.getByRole("tab", { name, exact: true })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const box = await tabs.boundingBox();
    expect(Math.abs(box.y - origin.y)).toBeLessThanOrEqual(1);
    expect(Math.abs(box.x - origin.x)).toBeLessThanOrEqual(1);
  }
});

test("任务封面和作品标题各自纵向对齐，不随标题长度漂移", async ({ page }) => {
  await openStudio(page, "tasks", 1440);
  for (const selector of [".studio-task-thumb", ".studio-task-title-copy"]) {
    const starts = await page
      .locator(selector)
      .evaluateAll((items) =>
        items.map((item) => item.getBoundingClientRect().left),
      );
    expect(starts.length).toBeGreaterThan(1);
    expect(Math.max(...starts) - Math.min(...starts)).toBeLessThanOrEqual(1);
  }
});

test("手机爆款搜索框和提交按钮同排，切换收藏后仍能返回搜索", async ({
  page,
}) => {
  await openStudio(page, "viral", 390);
  const search = page.getByRole("searchbox", { name: "搜索已上架视频" });
  const submit = page.getByRole("button", { name: "搜索已上架视频" });
  const input = await search.boundingBox();
  const button = await submit.boundingBox();
  expect(
    Math.abs(input.y + input.height / 2 - button.y - button.height / 2),
  ).toBeLessThanOrEqual(1);
  await page.getByRole("tab", { name: "我的收藏" }).click();
  await expect(search).toBeHidden();
  await page.getByRole("tab", { name: "全部爆款" }).click();
  await expect(search).toBeVisible();
});

test("手机打开历史诊断报告后，完整标题和两项作品操作均留在屏内", async ({
  page,
}) => {
  const account = {
    nickname: "演示账号",
    followerCount: 50000,
    awemeCount: 120,
  };
  const item = { id: "example", status: "SUCCEEDED", score: 72, account };
  const work = {
    awemeId: "example-work",
    title: "三层新中式小别墅的庭院布局与施工过程",
    digg: 3200,
    comment: 120,
    share: 90,
    collect: 60,
    recommended: true,
  };
  await page.route("**/api/account-diagnosis**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/availability")) {
      return route.fulfill({ json: { enabled: true, freeQuota: true } });
    }
    if (path.endsWith("/example")) {
      return route.fulfill({
        json: {
          ...item,
          report: {
            account,
            score: 72,
            rating: "正常",
            dimensions: [
              {
                key: "engagement",
                label: "互动健康度",
                score: 18,
                effective_full: 30,
                sub_scores: [],
              },
            ],
            risks: [],
            works: [work],
          },
        },
      });
    }
    return route.fulfill({ json: { items: [item] } });
  });
  await openStudio(page, "account-diagnosis", 360);
  await page.getByRole("button", { name: /演示账号/ }).click();
  const works = page.locator(".diag-works");
  await expect(works.getByText(work.title)).toBeVisible();
  await expectFits(page.locator(".diag-dimensions"));
  await expectFits(works);
  await expectFits(works.locator("td").first());
  for (const name of ["一键拆解", "复制链接"]) {
    const action = works.getByRole("button", { name });
    await action.scrollIntoViewIfNeeded();
    await expect(action).toBeInViewport({ ratio: 1 });
  }
});

test("发布页的选中项悬停时保留底色，键盘能移到下一页签", async ({ page }) => {
  await openStudio(page, "publishing", 1440);
  const nav = page.locator(".content-publish-navigation");
  const current = nav.getByRole("button", { name: "编辑发布" });
  const platform = page
    .locator('.content-platform-options button[aria-pressed="true"]')
    .first();
  for (const target of [platform, current]) {
    const background = await target.evaluate(
      (el) => getComputedStyle(el).backgroundColor,
    );
    await target.hover();
    await target.evaluate((el) =>
      Promise.all(el.getAnimations().map((animation) => animation.finished)),
    );
    await expect(target).toHaveCSS("background-color", background);
  }
  await current.focus();
  await page.keyboard.press("Tab");
  const drafts = nav.getByRole("button", { name: "草稿", exact: true });
  await expect(drafts).toBeFocused();
  await expect(drafts).toHaveCSS("outline-style", "solid");
  await page.keyboard.press("Enter");
  await expect(drafts).toHaveAttribute("aria-current", "page");
});

test("消息抽屉不会横向溢出，设置和返回保持可操作", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await openStudio(page, "workbench", 390);
  await page.getByRole("button", { name: "打开消息中心" }).click();
  const drawer = page.locator(".mc-drawer");
  await expect(drawer).toBeVisible();
  await expectFits(drawer);
  await drawer.getByRole("button", { name: "消息设置" }).click();
  await drawer.getByRole("button", { name: "返回" }).click();
  await expect(drawer.getByText("仅看未读")).toBeVisible();
});
