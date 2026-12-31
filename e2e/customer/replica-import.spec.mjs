import { expect, test } from "@playwright/test";
import { enterCustomerAccount } from "./workspace-navigation.mjs";

// 新账号的项目列表为空。模拟爆款和导入项目，保留真实的路由切换、草稿和选择器。
test("手动复刻导入列表外的已拆解项目，源画面可切换且口播绑定同一视频", async ({
  page,
}) => {
  await enterCustomerAccount(page, `e2e_import_${Date.now().toString(36)}`);
  const projectId = "replica-import";
  const sourceAssetId = "import-video";
  const projectUrl = `**/api/projects/${projectId}`;
  const mock = (url, json) =>
    page.route(url, (route) => route.fulfill({ json }));
  const version = (kind, payload) => ({
    id: `${kind}-1`,
    project_id: projectId,
    kind,
    version_number: 1,
    payload,
  });
  const shots = [
    {
      shot_id: "shot-1",
      start_time: 0,
      end_time: 8,
      shot_type: "中景",
      composition: "居中",
      camera_motion: "固定",
      subject: "主持人",
      action: "讲解",
      scene: "院门",
      spoken_text: "一起看看这栋房子。",
      transition: "无",
    },
  ];
  await mock("**/api/viral/videos/detail", {
    item: {
      platform: "douyin",
      videoId: "demo",
      title: "乡墅案例",
      author: "演示",
      durationMs: 8000,
    },
  });
  await mock("**/api/viral/videos/import-tasks", {
    status: "SUCCEEDED",
    projectId,
    sourceAssetId,
    canAnalyze: true,
  });
  await mock(projectUrl, {
    id: projectId,
    name: "乡墅案例",
    reference_asset_id: sourceAssetId,
    reference_upload_status: "READY",
    analysis_status: "READY",
  });
  await mock(
    `${projectUrl}/analysis/latest`,
    version("analysis", {
      analysis: { summary: "院门讲解", duration_seconds: 8, shots },
    }),
  );
  await mock(
    `${projectUrl}/shot-cards/latest`,
    version("shot_card", {
      source_analysis_version_id: "analysis-1",
      original_script: shots[0].spoken_text,
      shots,
    }),
  );
  await mock(`${projectUrl}/{scripts,prompts}/latest`, {
    version: null,
    stale: false,
  });
  await mock(
    `${projectUrl}/source-frames/latest`,
    version("source_frame_candidates", {
      requested_timestamps_seconds: [0, 1],
      candidates: [0, 1].map((time) => ({
        asset_id: `source-frame-${time}`,
        timestamp_seconds: time,
        score: null,
      })),
    }),
  );
  await mock("**/api/assets/source-frame-*/download-url", {
    url: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==",
  });
  await mock(
    `${projectUrl}/source-frames/confirm`,
    version("source_frame_selection", {
      source_frame_asset_id: "source-frame-1",
      timestamp_seconds: 1,
    }),
  );
  await mock(`${projectUrl}/first-frames/history`, []);
  await mock(`${projectUrl}/first-frame-tasks/active-or-latest`, null);

  const paidRequests = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      request.method() === "POST" &&
      (path.endsWith("/first-frame-tasks") ||
        path.endsWith("/first-frames/generate"))
    ) {
      paidRequests.push(path);
    }
  });
  await page.goto(
    "/?viralPlatform=douyin&viralVideoId=demo#studio/viral-detail",
  );
  const rewrite = page.waitForRequest(
    `${projectUrl}/script-rewrite-tasks/latest?*`,
  );
  await page.getByRole("button", { name: "手动复刻", exact: true }).click();
  await expect(page.getByRole("radio", { name: /候选源画面 1/ })).toBeChecked();
  await page.getByAltText("候选源画面 2").click();
  await expect(page.getByRole("radio", { name: /候选源画面 2/ })).toBeChecked();
  const confirm = page.waitForRequest(`${projectUrl}/source-frames/confirm`);
  const previousTask = page.waitForResponse(
    `${projectUrl}/first-frame-tasks/active-or-latest`,
  );
  await page.getByRole("button", { name: "使用这张画面" }).click();
  expect((await confirm).postDataJSON().source_frame_asset_id).toBe(
    "source-frame-1",
  );
  await previousTask;
  await expect(
    page.getByRole("button", { name: "生成候选首帧" }),
  ).toBeDisabled();
  expect(
    new URL((await rewrite).url()).searchParams.get("source_asset_id"),
  ).toBe(sourceAssetId);
  expect(paidRequests).toEqual([]);
});
