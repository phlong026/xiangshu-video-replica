import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";
import {
  enterCustomerAccount,
  openCustomerCenter,
} from "./workspace-navigation.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const runDir = process.env.CUSTOMER_E2E_RUN_DIR;
// 本专项需要独占回环 PG、独立运行目录及 Playwright --output 路径。
test.skip(
  process.env.CUSTOMER_E2E_TOPIC_REPORT !== "1",
  "需要独立的 R07 合成报告夹具",
);

test("合成授权报告选题经确认交接文案工坊", async ({
  page,
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  if (!runDir) throw new Error("CUSTOMER_E2E_RUN_DIR is required");
  if (
    process.env.VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED !== "1" ||
    process.env.VIDEO_REPLICA_R07_FIXED_AUTHORITY_FILE !==
      path.join(runDir, "trusted-local-authority.json")
  ) {
    throw new Error("测试需要启用 V2 并将受控授权文件放在本轮运行目录中");
  }
  await enterCustomerAccount(page, "e2e_topic_master");
  await openCustomerCenter(page);
  await page.getByRole("tab", { name: "子账号管理", exact: true }).click();
  await page.getByLabel("用户名", { exact: true }).fill("e2e_topic_sub");
  await page.getByLabel("显示名称", { exact: true }).fill("合成选题账号");
  await page.getByLabel("初始密码（可选）", { exact: true }).fill("test-6");
  await page.getByRole("button", { name: "创建子账号", exact: true }).click();
  await expect(
    page.locator(".sub-account-card").filter({ hasText: "e2e_topic_sub" }),
  ).toBeVisible();
  const context = await browser.newContext({
    baseURL: testInfo.project.use.baseURL,
  });
  try {
    const sub = await context.newPage();
    await enterCustomerAccount(sub, "e2e_topic_sub", false);
    const state = JSON.parse(
      readFileSync(path.join(runDir, "run.json"), "utf8"),
    );
    const seeded = spawnSync(
      state.python,
      [path.join(here, "seed_topic_report.py"), "e2e_topic_sub"],
      {
        env: { ...process.env, CUSTOMER_E2E_DATABASE_URL: state.dsn },
        encoding: "utf8",
        timeout: 180_000,
      },
    );
    if (seeded.status !== 0)
      throw new Error(
        `report fixture failed: ${String(seeded.error ?? seeded.stderr).replaceAll(state.dsn, "[database]")}`,
      );
    const identity = JSON.parse(seeded.stdout.trim().split("\n").at(-1));
    // 只恢复测试夹具已完成的任务；报告和创作接口仍经真实浏览器会话读取。
    await sub.evaluate((value) => {
      localStorage.setItem(
        `account-diagnosis-v2:${value.actorId}:customer:false:false`,
        JSON.stringify({
          key: "customer-topic-e2e",
          fingerprint: "synthetic",
          maxCredits: 8,
          taskId: value.taskId,
          reportId: value.reportId,
        }),
      );
    }, identity);
    const reportResponse = sub.waitForResponse((r) =>
      r
        .url()
        .endsWith(`/api/account-diagnosis/v2/reports/${identity.reportId}`),
    );
    await sub.goto("/#studio/account-diagnosis");
    const response = await reportResponse;
    expect(response.status()).toBe(200);
    const report = await response.json();
    expect(report.reportId).toBe(identity.reportId);
    expect(report.snapshotVersion).toBe(2);
    const topic = report.report.modules.topics.data[0];
    expect(topic.topicId).toBeTruthy();
    const card = sub
      .locator("section")
      .filter({
        has: sub.getByRole("heading", {
          name: topic.titleCandidates[0],
          exact: true,
        }),
      })
      .last();
    await expect(card).toBeVisible();
    const draftResponse = sub.waitForResponse(
      (r) =>
        r.url().endsWith("/api/account-diagnosis/v2/creation-drafts") &&
        r.request().method() === "POST",
    );
    await card.getByRole("button", { name: "使用此选题" }).click();
    const prepared = await draftResponse;
    expect(prepared.status()).toBe(200);
    const draft = await prepared.json();
    expect(draft.actorId).toBe(identity.actorId);
    expect(draft.selection).toMatchObject({
      reportId: identity.reportId,
      snapshotVersion: 2,
      itemId: topic.topicId,
    });
    expect(draft.topic).toMatchObject(topic);
    const dialog = sub.getByRole("dialog", { name: "确认专属选题" });
    await expect(dialog).toContainText(topic.opening);
    const confirmation = sub.waitForResponse(
      (r) =>
        r.url().endsWith(`/creation-drafts/${draft.draftId}/confirm-topic`) &&
        r.request().method() === "POST",
    );
    await dialog.getByRole("button", { name: "确认并进入文案工坊" }).click();
    const confirmed = await confirmation;
    expect(confirmed.status()).toBe(200);
    expect(await confirmed.json()).toMatchObject({
      ...topic,
      actorId: identity.actorId,
      reportId: identity.reportId,
      snapshotVersion: 2,
    });
    const brief = sub
      .locator("section")
      .filter({ has: sub.getByRole("heading", { name: "账号诊断选题" }) })
      .last();
    await expect(brief).toContainText(topic.titleCandidates[0]);
    await expect(brief).toContainText(topic.opening);
    await expect(brief).toContainText(topic.rationale.text);
    await expect(brief).toContainText(topic.format);
    for (const material of topic.materials)
      await expect(brief).toContainText(material);
    await brief.locator("details summary").click();
    await expect(brief).toContainText(`报告 ${identity.reportId} · 版本 2`);
    await expect(brief).toContainText(topic.evidenceRefs.join("、"));
    await sub.screenshot({
      path: testInfo.outputPath("topic-workshop.png"),
      fullPage: true,
    });
  } finally {
    await context.close();
  }
});
