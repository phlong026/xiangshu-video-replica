import { randomUUID } from "node:crypto";
import { expect, test } from "@playwright/test";

const actor = "ad10-browser-fixture";
const projectId = "project-a";
const draftId = "10000000-0000-4000-8000-000000000001";
const receiptId = "10000000-0000-4000-8000-000000000002";
const laterReceiptId = "10000000-0000-4000-8000-000000000003";
const prompt = {
  id: "prompt-a1",
  project_id: projectId,
  asset_id: "frame-a",
  kind: "h3_prompt",
  version_number: 1,
  payload: {
    source_analysis_version_id: "analysis-a1",
    shot_card_version_id: "shots-a1",
    first_frame_selection_version_id: "selected-frame-a",
    first_frame_asset_id: "frame-a",
    prompt_text: "授权合成场景：镜头保持稳定。",
    output_duration_seconds: 8,
    resolution: "768P",
    ratio: "adaptive",
  },
};
const frame = {
  id: "asset:frame-a",
  asset_id: "frame-a",
  title: "受控 A 首帧",
  media_type: "image",
  group: "首帧",
  source: "project",
};
const draft = {
  id: "receipt-browser-draft",
  videoName: "受控诊断 A",
  script: { id: "script-a", text: "", confirmed: false },
  projectId,
  diagnosisAnalysis: {
    confirmationDraftId: draftId,
    projectId,
    assetId: "video-a",
    taskId: "analysis-task-a",
    resultVersionId: "analysis-a1",
  },
  sourceAssetId: "video-a",
  analysisTaskId: "analysis-task-a",
  firstFrameId: "frame-a",
  firstFrameSelectionVersionId: "selected-frame-a",
  frameConfirmed: true,
  prompt: prompt.payload.prompt_text,
  duration: 8,
  ratio: "adaptive",
  finalSnapshot: {
    inputKey: "scoped-a1",
    versionId: prompt.id,
    scriptVersionId: "script-a",
    shotCardVersionId: "shots-a1",
    promptVersion: prompt,
  },
};
const emptyPage = { items: [], next_cursor: null, total: 0, has_more: false };

async function installFixture(page, scenario) {
  const credentials = {
    device_token: randomUUID(),
    session_token: randomUUID(),
  };
  const quoteTokens = { original: randomUUID(), changed: randomUUID() };
  // 使用客户正式入口。隔离会话与全部 API，真实权限及账务另由 PG 测试执行。
  await page.addInitScript((credentials) => {
    window.isTauri = true;
    window.__TAURI_INTERNALS__ = {
      invoke: async (command) => {
        if (command === "customer_load_credentials") {
          return {
            ...credentials,
            identity: { account_type: "MASTER" },
          };
        }
        if (command === "customer_save_credentials") return;
        if (command === "customer_device_instance_id") return "ad10-fixture";
        if (command === "plugin:app|version") return "2.6.18";
        if (command === "list_local_publish_accounts") return [];
        throw new Error(`未提供此桌面操作夹具：${command}`);
      },
    };
  }, credentials);
  const observed = {
    quoteTokens,
    registration: [],
    admissions: [],
    promptReads: [],
    recovery: [],
    quotes: [],
  };
  let cloudDraft = draft;
  let pending;
  let accepted;
  const batch = {
    id: "batch-ad10",
    display_name: draft.videoName,
    project_id: null,
    prompt_version_id: "",
    creation_kind: "independent",
    status: "QUEUED",
    quantity: 1,
    stale: false,
    progress: { total_count: 1, terminal_count: 0, progress_percent: 0 },
    tasks: [],
  };
  const session = {
    user_id: actor,
    username: actor,
    ...credentials,
    session_epoch: 1,
    session_lease_expires_at: new Date(Date.now() + 3_600_000).toISOString(),
    account_type: "MASTER",
  };
  const denyUse = {
    status: 404,
    json: {
      detail: {
        code: "DIAGNOSIS_VIDEO_USE_UNAVAILABLE",
        message: "参考作品的视频创作用途许可已不可用。",
      },
    },
  };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const { pathname, search } = new URL(request.url());
    const method = request.method();
    let json = [];
    if (pathname.includes("/sessions/")) json = session;
    else if (pathname.endsWith("/profile")) {
      json = {
        ...session,
        display_name: "受控诊断验收",
        joined_at: "2026-10-12T00:00:00Z",
      };
    } else if (
      pathname.endsWith("/wallet") ||
      pathname.endsWith("/center-summary")
    ) {
      json = { user_id: actor, available_credits: 100, reserved_credits: 0 };
    } else if (pathname === "/api/studio/drafts/copy") {
      if (method === "PUT") cloudDraft = request.postDataJSON().payload;
      json = {
        payload: cloudDraft,
        revision: 1,
        updated_at: new Date().toISOString(),
      };
    } else if (pathname.endsWith("/materials/resolve")) {
      json = { items: [frame], unavailable_ids: [] };
    } else if (pathname.endsWith("/download-url")) {
      json = { url: "/favicon.ico" };
    } else if (pathname.includes("/materials")) {
      json = { ...emptyPage, items: [frame], total: 1 };
    } else if (pathname.endsWith("/capabilities")) {
      json = { i2v_enabled: true, last_frame_enabled: true, max_quantity: 1 };
    } else if (pathname === "/api/generation/price-quote") {
      observed.quotes.push(search);
      const original = observed.admissions.length === 0;
      json = {
        duration_seconds: 8,
        quantity: 1,
        resolution: "768P",
        estimated_seconds: 8,
        unit_credits: original ? 1 : 2,
        estimated_credits: original ? 8 : 16,
        max_credits: original ? 8 : 16,
        quote_token: original ? quoteTokens.original : quoteTokens.changed,
        quote_expires_at: Math.floor(Date.now() / 1000) + 300,
      };
    } else if (pathname.endsWith("/prompts/latest")) {
      observed.promptReads.push(search);
      json = { version: prompt, stale: false, stale_reasons: [] };
    } else if (
      pathname === "/api/independent/video-confirmation-receipts/recovery"
    ) {
      if (scenario === "deny-admission" && pending)
        return route.fulfill(denyUse);
      if (scenario === "legacy-unknown") {
        return route.fulfill({
          status: 409,
          json: {
            detail: {
              code: "DIAGNOSIS_VIDEO_HISTORY_UNCERTAIN",
              message:
                "无法从此旧草稿确定原提交结果。请到任务中心和积分流水核对，再返回诊断报告重新确认。",
            },
          },
        });
      }
      if (scenario === "legacy-accepted") {
        accepted = batch;
        pending = { display_name: batch.display_name, max_credits: 8 };
      }
      if (scenario === "legacy-mixed" && !accepted) {
        if (method === "GET") {
          return route.fulfill({
            json: {
              status: "pending",
              receipt_id: laterReceiptId,
              batch_id: null,
              display_name: "旧页面上的后续登记",
              max_credits: 16,
            },
          });
        }
        observed.recovery.push(request.postDataJSON());
        accepted = batch;
        pending = { display_name: batch.display_name, max_credits: 8 };
      } else if (method === "POST") {
        const attempt = request.postDataJSON();
        observed.recovery.push(attempt);
        if (attempt.action === "discard" && !accepted) pending = undefined;
        else if (pending && !accepted) {
          observed.admissions.push({
            header: `diagnosis-video:${receiptId}`,
            body: pending,
          });
          accepted = batch;
        }
      }
      json = {
        status: accepted ? "accepted" : pending ? "pending" : "empty",
        receipt_id: pending ? receiptId : null,
        batch_id: accepted?.id ?? null,
        display_name: pending?.display_name ?? null,
        max_credits: pending?.max_credits ?? null,
        spec: pending
          ? {
              output_duration_seconds: 8,
              resolution: "768P",
              ratio: "adaptive",
              quantity: 1,
            }
          : null,
      };
    } else if (pathname === "/api/independent/video-confirmation-receipts") {
      observed.registration.push(request.postDataJSON());
      if (scenario === "deny-registration") return route.fulfill(denyUse);
      pending = request.postDataJSON().video;
      json = {
        receipt_id: receiptId,
        expires_at: new Date(Date.now() + 300_000).toISOString(),
      };
    } else if (pathname === "/api/independent/video-tasks") {
      observed.admissions.push({
        header: request.headers()["idempotency-key"],
        body: request.postDataJSON(),
      });
      if (scenario === "deny-admission") return route.fulfill(denyUse);
      if (observed.admissions.length === 1) {
        if (scenario === "accepted-reload") accepted = batch;
        return route.abort("connectionreset");
      }
      accepted = batch;
      json = batch;
    } else if (pathname === `/api/generation-batches/${batch.id}`) {
      json = batch;
    } else if (
      pathname === "/api/generation-batches" ||
      pathname === "/api/oral/tasks" ||
      pathname.includes("simple-characters/library")
    ) {
      json = emptyPage;
    } else if (method !== "GET" && !pathname.includes("/read")) {
      return route.fulfill({
        status: 403,
        json: { detail: "此操作不属于受控验收" },
      });
    }
    return route.fulfill({ json });
  });
  return observed;
}

for (const action of ["retry", "discard"]) {
  test(`AD-10 升级后处理旧页面上的后续登记 ${action}`, async ({ page }) => {
    const observed = await installFixture(page, "legacy-mixed");
    await page.goto("/#studio/video");
    const open = async () => {
      await page.getByRole("button", { name: "恢复上次内容" }).click();
      await page.getByRole("button", { name: "生成视频", exact: true }).click();
      return page.getByRole("dialog", { name: "生成确认 · 视频生成" });
    };
    let dialog = await open();
    await expect(dialog.getByText("原确认 16 积分")).toBeVisible();
    await dialog
      .getByRole("button", {
        name: action === "retry" ? "重试原提交" : "核对并放弃未受理的原提交",
      })
      .click();
    await expect(dialog).toBeHidden();
    expect(observed.recovery).toEqual([
      {
        confirmation_draft_id: draftId,
        prompt_version_id: prompt.id,
        receipt_id: laterReceiptId,
        action,
      },
    ]);
    await page.reload();
    dialog = await open();
    await expect(dialog.getByText("原确认 8 积分")).toBeVisible();
    await expect(
      dialog.getByRole("button", { name: "查看原任务" }),
    ).toBeEnabled();
    await expect(
      dialog.getByRole("button", { name: "确认费用并提交" }),
    ).toHaveCount(0);
    expect(observed.quotes).toHaveLength(0);
    expect(observed.registration).toHaveLength(0);
    expect(observed.admissions).toHaveLength(0);
  });
}

for (const scenario of ["legacy-accepted", "legacy-unknown"]) {
  test(`AD-10 升级后恢复既存诊断云稿 ${scenario}`, async ({ page }) => {
    const observed = await installFixture(page, scenario);
    await page.goto("/#studio/video");
    await page.getByRole("button", { name: "恢复上次内容" }).click();
    await page.getByRole("button", { name: "生成视频", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "生成确认 · 视频生成" });
    const confirm = dialog.getByRole("button", { name: "确认费用并提交" });
    if (scenario === "legacy-accepted") {
      await expect(dialog.getByText("原确认 8 积分")).toBeVisible();
      await expect(confirm).toHaveCount(0);
      await dialog.getByRole("button", { name: "查看原任务" }).click();
      await expect(dialog).toBeHidden();
    } else {
      await expect(dialog.getByRole("alert")).toContainText(
        "请到任务中心和积分流水核对",
      );
      await expect(confirm).toBeDisabled();
      await expect(
        dialog.getByRole("button", { name: "重试原提交" }),
      ).toHaveCount(0);
      await expect(dialog.getByText("尚未提交 · 未扣费")).toHaveCount(0);
    }
    expect(observed.quotes).toHaveLength(0);
    expect(observed.registration).toHaveLength(0);
    expect(observed.admissions).toHaveLength(0);
    expect(observed.recovery).toHaveLength(0);
  });
}

for (const scenario of ["replay", "deny-registration", "deny-admission"]) {
  test(`AD-10 客户工作台确认回执 ${scenario}`, async ({ page }) => {
    const observed = await installFixture(page, scenario);
    await page.goto("/#studio/video");
    await page.getByRole("button", { name: "恢复上次内容" }).click();
    await page.getByRole("button", { name: "生成视频", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "生成确认 · 视频生成" });
    const confirm = dialog.getByRole("button", { name: "确认费用并提交" });
    await expect(confirm).toBeEnabled();
    await expect(dialog.getByText("受控 A 首帧")).toBeVisible();
    await expect(dialog.getByText(/8 积分/)).toBeVisible();
    expect(observed.promptReads).toEqual([]);
    expect(observed.registration).toEqual([]);
    expect(observed.admissions).toEqual([]);

    await confirm.click();
    if (scenario !== "replay") {
      await expect(dialog.getByRole("alert").first()).toContainText(
        "视频创作用途许可已不可用",
      );
      expect(observed.admissions).toHaveLength(
        scenario === "deny-registration" ? 0 : 1,
      );
    } else {
      await expect(dialog.getByText(/请核对任务及流水/)).toBeVisible();
      await dialog.getByRole("button", { name: "关闭" }).click();
      await page.getByRole("button", { name: "生成视频", exact: true }).click();
      await expect(dialog.getByText("原确认 8 积分")).toBeVisible();
      await dialog.getByRole("button", { name: "重试原提交" }).click();
      await expect(dialog).toBeHidden();
      expect(observed.admissions).toHaveLength(2);
      expect(observed.admissions[0]).toEqual(observed.admissions[1]);
    }
    expect(
      new URLSearchParams(observed.promptReads[0]).get("analysis_id"),
    ).toBe("analysis-a1");
    expect(observed.registration).toHaveLength(1);
    expect(observed.registration[0]).toMatchObject({
      confirmation_draft_id: draftId,
      prompt_version_id: prompt.id,
      video: {
        first_frame_asset_id: "frame-a",
        prompt_text: prompt.payload.prompt_text,
        quote_token: observed.quoteTokens.original,
        max_credits: 8,
      },
    });
    for (const admission of observed.admissions) {
      expect(admission.header).toBe(`diagnosis-video:${receiptId}`);
      expect(admission.body).toEqual(observed.registration[0].video);
    }
  });
}

for (const scenario of [
  "accepted-reload",
  "pending-reload",
  "discard-reload",
]) {
  test(`AD-10 云稿连续刷新 ${scenario}`, async ({ page }) => {
    const observed = await installFixture(page, scenario);
    await page.goto("/#studio/video");
    const open = async () => {
      await page.getByRole("button", { name: "恢复上次内容" }).click();
      await page.getByRole("button", { name: "生成视频", exact: true }).click();
      return page.getByRole("dialog", { name: "生成确认 · 视频生成" });
    };
    let dialog = await open();
    const name = dialog.getByRole("textbox", { name: "视频名称" });
    await expect(name).toBeEnabled();
    await name.fill("");
    await name.pressSequentially("完整确认名称 A-frame");
    await expect(dialog).toBeVisible();
    await expect(name).toHaveValue("完整确认名称 A-frame");
    expect(observed.registration).toHaveLength(0);
    await dialog.getByRole("button", { name: "确认费用并提交" }).click();
    await expect(dialog.getByText("原确认 8 积分")).toBeVisible();
    for (let i = 0; i < 2; i++) {
      await page.reload();
      dialog = await open();
      await expect(dialog.getByText("原确认 8 积分")).toBeVisible();
      await expect(
        dialog.getByRole("textbox", { name: "视频名称" }),
      ).toHaveValue("完整确认名称 A-frame");
      await expect(
        dialog.getByText("768P · 8 秒 · 1 条 · adaptive"),
      ).toBeVisible();
      await expect(
        dialog.getByRole("button", { name: "确认费用并提交" }),
      ).toHaveCount(0);
      expect(observed.registration).toHaveLength(1);
      expect(observed.admissions).toHaveLength(1);
    }
    if (scenario === "accepted-reload") {
      await dialog.getByRole("button", { name: "查看原任务" }).click();
      await expect(dialog).toBeHidden();
      expect(observed.admissions).toHaveLength(1);
    } else if (scenario === "discard-reload") {
      await dialog
        .getByRole("button", { name: "核对并放弃未受理的原提交" })
        .click();
      await expect(dialog.getByText(/16 积分/)).toBeVisible();
      await expect(
        dialog.getByRole("button", { name: "确认费用并提交" }),
      ).toBeEnabled();
      expect(observed.admissions).toHaveLength(1);
    } else {
      await dialog.getByRole("button", { name: "重试原提交" }).click();
      await expect(dialog).toBeHidden();
      expect(observed.admissions).toHaveLength(2);
      expect(observed.admissions[0]).toEqual(observed.admissions[1]);
      expect(observed.recovery).toHaveLength(1);
    }
    expect(observed.registration[0].video.display_name).toBe(
      "完整确认名称 A-frame",
    );
  });
}
