import { webcrypto } from "node:crypto";
import { afterEach, describe, expect, it, vi } from "vitest";
import { measureStudio } from "./test/measureStudio";
import { sampleFactsShot } from "./test/shotFacts";

const nativeDownload = vi.hoisted(() => ({
  isTauri: vi.fn(() => false),
  invoke: vi.fn(),
  listen: vi.fn(),
}));
vi.mock("@tauri-apps/api/core", () => ({
  isTauri: nativeDownload.isTauri,
  invoke: nativeDownload.invoke,
}));
vi.mock("@tauri-apps/api/event", () => ({ listen: nativeDownload.listen }));

import {
  analysisFailureReference,
  applySavedGenerationPrompt,
  archiveGenerationTask,
  attachCustomerSessionToken,
  CUSTOMER_SESSION_EXPIRED_EVENT,
  CUSTOMER_SESSION_REPLACED_EVENT,
  CUSTOMER_SESSION_REVOKED_EVENT,
  cancelGenerationBatch,
  cancelOralTask,
  cancelSourceFrameTask,
  chooseProjectMainCharacterVersion,
  clearMaterialCache,
  compileGenerationPrompt,
  completeMaterialUpload,
  completeVideoUpload,
  confirmFirstFrame,
  confirmOralVoice,
  confirmSourceFrame,
  createGenerationBatch,
  createGenerationResultPreviewUrl,
  createGenerationTaskPreviewUrl,
  createMaterialUploadIntent,
  createOralAvatarClone,
  createOralConsent,
  createOralTask,
  createOralVoiceClone,
  createProject,
  createScriptVersion,
  createVideoUploadIntent,
  customerVisibleErrorMessage,
  deleteStudioSavedScript,
  downloadCharacterAsset,
  downloadGenerationResult,
  downloadGenerationTaskResult,
  downloadMaterialAsset,
  evictMaterialCachedPreview,
  extractSourceFrames,
  fetchReplicaPromptHistory,
  fetchViralVideoSource,
  generateFirstFrames,
  getAssetDownloadUrl,
  getCachedCharacterAssetUrl,
  getCharacterReferenceRecommendation,
  getCurrentUser,
  getGenerationBatch,
  getGenerationPriceQuote,
  getGenerationResultDownloadUrl,
  getGenerationRuntimeLimits,
  getHealth,
  getLatestGenerationPrompt,
  getLatestProjectFirstFrames,
  getLatestReplicaPromptTask,
  getLatestScriptRewriteTask,
  getLatestScriptVersion,
  getMaterialBatchPreviews,
  getMaterialCachedPreview,
  getMaterialCachedPreviews,
  getMaterialCacheUsage,
  getOralResultLink,
  getOralTask,
  getProject,
  getScriptFromAudioTask,
  getSettings,
  getStudioDraft,
  hideMaterial,
  initiateUploadedReplicaPipeline,
  listCharacterSceneLooksPage,
  listGenerationBatches,
  listMaterials,
  listOralAvatars,
  listOralTasksPage,
  listOralVoices,
  listProjectCharacterVersions,
  listProjects,
  listReplicaPipelineCharacters,
  listReplicaPipelines,
  listSavedGenerationPrompts,
  listSimpleCharacterLibraryPage,
  listViralVideos,
  lockGenerationPrompt,
  publishBrowserRequest,
  putMaterial,
  REQUEST_TIMEOUT_MS,
  readAnalysisPayload,
  readFirstFrameCandidates,
  readFirstFrameSelectionPayload,
  readReplicaPromptShots,
  readReplicaPromptSpokenScript,
  readShotCardPayload,
  readShotConsistencyIssues,
  readSourceReview,
  reconcileUncertainTask,
  regenerateGenerationBatch,
  regenerateGenerationTask,
  renameOralAvatar,
  renameOralVoice,
  resolveApiBaseUrl,
  resolveViralLink,
  retryGenerationTask,
  retryOralTaskArchive,
  reviseGenerationPrompt,
  rewriteProjectScript,
  SESSION_EXPIRED_EVENT,
  saveGenerationPrompt,
  saveShotCards,
  saveStudioDraft,
  selectCharacterReferences,
  setCustomerSessionToken,
  setInternalAccessToken,
  startVideoAnalysis,
  updateMaterial,
  updateSimpleCharacterProfile,
  uploadMaterial,
  uploadReferenceVideo,
  waitForAnalysisTask,
  waitForCharacterSheetTask,
  waitForFirstFrameTask,
  waitForGenerationReconcileOperation,
  waitForReplicaPromptTask,
  waitForScriptRewriteTask,
  waitForSourceFrameTask,
} from "./api";

it("工作台基准：草稿读写、资产改名和删除分别保留版本、编码、正文与当前凭据", async () => {
  const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
    Response.json({ revision: 8, deleted: true }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const token = crypto.randomUUID();
  const detach = attachCustomerSessionToken(token);
  try {
    await measureStudio(
      "workspace-api",
      async () => {
        await getStudioDraft("copy");
        await saveStudioDraft("copy", { text: "庭院" }, false, 0);
        await renameOralVoice("a/b ?", "本人的声音");
        await deleteStudioSavedScript("a/b ?");
      },
      () => ({ requests: fetchMock.mock.calls.length }),
    );
    const calls = fetchMock.mock.calls.slice(-4);
    expect(
      calls.map(([url, init]) => [
        new URL(url).pathname,
        init.method ?? "GET",
        init.body && JSON.parse(String(init.body)),
      ]),
    ).toEqual([
      ["/api/studio/drafts/copy", "GET", undefined],
      [
        "/api/studio/drafts/copy",
        "PUT",
        {
          payload: { text: "庭院" },
          script_confirmed: false,
          expected_revision: 0,
        },
      ],
      ["/api/oral/voices/a%2Fb%20%3F", "PATCH", { title: "本人的声音" }],
      ["/api/studio/saved-scripts/a%2Fb%20%3F", "DELETE", undefined],
    ]);
    for (const [, init] of calls) {
      const headers = new Headers(init.headers);
      expect(headers.get("Authorization")).toBe(`Bearer ${token}`);
      expect(headers.get("Content-Type")).toBe(
        init.body ? "application/json" : null,
      );
    }
  } finally {
    detach();
    vi.unstubAllGlobals();
  }
});

describe("上传复刻发起契约", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("把本次上传原名作为请求级标题快照提交", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "pipeline-1",
          projectId: "project-1",
          status: "ENQUEUED",
          replay: false,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await initiateUploadedReplicaPipeline({
      projectId: "project-1",
      sourceAssetId: "asset-1",
      sourceFilename: "乡墅一家人.mp4",
      characterVersionId: "character-1",
      idempotencyKey: "upload-replica-key",
    });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/viral/replica-pipelines/upload",
    );
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({
      project_id: "project-1",
      source_asset_id: "asset-1",
      source_filename: "乡墅一家人.mp4",
      character_version_id: "character-1",
      idempotency_key: "upload-replica-key",
      preprocess_acknowledged: true,
    });
  });
});

describe("复刻任务列表页结构", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("上传项目查询场景时传编码后的 project_id，爆款查询不带项目", async () => {
    const fetchMock = vi.fn().mockImplementation(
      () =>
        new Response(JSON.stringify({ characters: [] }), {
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await listReplicaPipelineCharacters();
    await listReplicaPipelineCharacters("project/a");

    const path = "http://127.0.0.1:8000/api/viral/replica-pipelines/characters";
    expect(fetchMock.mock.calls[0]?.[0]).toBe(path);
    expect(fetchMock.mock.calls[1]?.[0]).toBe(`${path}?project_id=project%2Fa`);
  });

  it("页响应缺少 items 时在 API 边界拒绝，不让上层误清其他任务", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({}),
      }),
    );

    await expect(listReplicaPipelines()).rejects.toThrow(
      "复刻任务列表响应格式错误",
    );
  });

  // 参数名必须与服务端形参同名：服务端读的是 project_id，不认驼峰，也不会报错——
  // 名字对不上时过滤被静默忽略，会拿到别的项目的一键记录。
  it("按项目查复刻任务时用 project_id 带进查询串", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ items: [], nextCursor: null, total: 0 }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await listReplicaPipelines({ limit: 1, projectId: "project-1" });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/viral/replica-pipelines?limit=1&project_id=project-1",
    );
  });
});

describe("长视频轮询的账号生命周期", () => {
  it("工作台基准：七种任务同号互不串用，同类并发共享，终态后可重查", async () => {
    const fetcher = vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ id: "same", status: "SUCCEEDED", result: {} }),
    }));
    vi.stubGlobal("fetch", fetcher);
    const queries = [
      waitForAnalysisTask,
      waitForReplicaPromptTask,
      waitForScriptRewriteTask,
      waitForGenerationReconcileOperation,
      waitForSourceFrameTask,
      waitForCharacterSheetTask,
      waitForFirstFrameTask,
    ];
    await measureStudio(
      "shared-poll",
      async () => {
        const start = fetcher.mock.calls.length;
        await Promise.all(
          queries.flatMap((query) =>
            Array.from({ length: 25 }, () => query("same")),
          ),
        );
        const calls = fetcher.mock.calls.slice(start);
        expect(calls).toHaveLength(queries.length);
        expect(new Set(calls.map(([url]) => url)).size).toBe(queries.length);
      },
      () => ({ requests: fetcher.mock.calls.length }),
    );
  });

  it("拆解状态回调报错不影响其他订阅者，失败后同号可重新查询", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          id: "same",
          status: "FAILED",
          request_id: "r",
          error_code: "X",
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "same", status: "SUCCEEDED" }),
      });
    vi.stubGlobal("fetch", fetcher);
    const received = vi.fn();
    const responses = await Promise.allSettled([
      waitForReplicaPromptTask("same", () => {
        throw new Error("view unmounted");
      }),
      waitForReplicaPromptTask("same", received),
    ]);
    for (const response of responses)
      expect(response).toMatchObject({
        status: "rejected",
        reason: { taskId: "same", requestId: "r", code: "X" },
      });
    expect(received).toHaveBeenCalledOnce();
    await expect(waitForReplicaPromptTask("same")).resolves.toMatchObject({
      status: "SUCCEEDED",
    });
    expect(received).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    setCustomerSessionToken(null);
  });

  it("已终止的页面不发出任务请求", async () => {
    const controller = new AbortController();
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    controller.abort();
    await expect(
      waitForReplicaPromptTask("aborted-task", undefined, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("切换账号终止正在进行的任务请求", async () => {
    const controller = new AbortController();
    let requestSignal: AbortSignal | null | undefined;
    const fetcher = vi.fn((_url: string, init: RequestInit) => {
      requestSignal = init.signal;
      return new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener("abort", () =>
          reject(new DOMException("Aborted", "AbortError")),
        );
      });
    });
    vi.stubGlobal("fetch", fetcher);
    const pending = waitForReplicaPromptTask(
      "running-task",
      undefined,
      controller.signal,
    );
    const rejected = expect(pending).rejects.toMatchObject({
      name: "AbortError",
    });
    controller.abort();
    await rejected;
    expect(requestSignal?.aborted).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("旧账号在退避等待时退出后不再轮询，新账号的同ID查询不会复用旧请求", async () => {
    vi.useFakeTimers();
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "shared-id", status: "RUNNING" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "shared-id", status: "SUCCEEDED" }),
      });
    vi.stubGlobal("fetch", fetcher);
    const first = new AbortController();
    setCustomerSessionToken("test-session-a");
    const previous = waitForReplicaPromptTask(
      "shared-id",
      undefined,
      first.signal,
    );
    const rejected = expect(previous).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.advanceTimersByTimeAsync(0);
    first.abort();
    setCustomerSessionToken("test-session-b");
    const second = new AbortController();
    await expect(
      waitForReplicaPromptTask("shared-id", undefined, second.signal),
    ).resolves.toMatchObject({ status: "SUCCEEDED" });
    await vi.advanceTimersByTimeAsync(1500);
    await rejected;
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(
      new Headers(fetcher.mock.calls[1][1].headers).get("Authorization"),
    ).toBe("Bearer test-session-b");
  });

  it("未绑定页面生命周期的兼容调用继续共享同一任务轮询", async () => {
    const fetcher = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "compat-task", status: "SUCCEEDED" }),
    });
    vi.stubGlobal("fetch", fetcher);
    await Promise.all([
      waitForReplicaPromptTask("compat-task"),
      waitForReplicaPromptTask("compat-task"),
    ]);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});

describe("分镜一致性与扩展信息", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("长视频解析保留全部结构化事实和原始证据", () => {
    const shot = sampleFactsShot();
    expect(readReplicaPromptShots([shot])[0]?.facts).toEqual(shot.facts);
  });

  it.each([{ no_schema: true }, ["损坏的结构"], "损坏的结构", false, 123])(
    "长片保留损坏的原始事实 %j，不静默丢弃",
    (raw) => {
      expect(
        readReplicaPromptShots([{ ...sampleFactsShot(), facts: raw }])[0]
          ?.facts,
      ).toEqual(raw);
    },
  );

  it("短片恢复与保存保留事实和原片校对元信息", async () => {
    const shots = [sampleFactsShot()];
    const sourceReview = {
      status: "INCOMPLETE",
      attempted: true,
      issues: [
        {
          code: "SOURCE_REVIEW_INCOMPLETE",
          shot_id: "s1",
          message: "门旁人物动作待确认",
        },
      ],
    };
    const version = {
      id: "card-1",
      project_id: "project-1",
      asset_id: "asset-1",
      kind: "shot_cards",
      version_number: 1,
      created_by_user_id: null,
      created_at: "2026-11-23T00:00:00Z",
      payload: {
        source_analysis_version_id: "analysis-1",
        duration_seconds: 4,
        shots,
        source_review: sourceReview,
      },
    };
    expect(readShotCardPayload(version)).toMatchObject({
      shots,
      source_review: sourceReview,
    });
    expect(
      readAnalysisPayload({
        ...version,
        payload: {
          analysis: {
            summary: "庭院",
            duration_seconds: 4,
            original_script: "",
            shots,
            source_review: sourceReview,
          },
        },
      }),
    ).toMatchObject({ shots, source_review: sourceReview });
    const fetcher = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => version });
    vi.stubGlobal("fetch", fetcher);
    await saveShotCards("analysis-1", shots);
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ shots });
  });

  it("损坏的复核问题不能过滤成空数组后被误报通过", () => {
    expect(
      readSourceReview({
        status: "PASSED",
        attempted: true,
        issues: [{ message: { invalid: true } }],
      })?.status,
    ).toBe("INCOMPLETE");
  });

  it("长视频保留结构化运动、动作边界与环境信息", () => {
    const shot = {
      shot_id: "s1",
      start_time: 0.125,
      end_time: 1.375,
      subject: "讲解者",
      action: "走向门口",
      segment_kind: "ACTION_BEAT",
      boundary_reason: "同镜头内开始走动",
      scene_lighting: "左侧柔光",
      ambient_sound: "鸟鸣",
      motion: {
        subject_motion_state: "WALKING+GESTURING_ONLY",
        subject_direction: "unknown",
        subject_displacement: "走向门口",
        hand_action: "抬手",
        camera_motion: "ORBIT",
        relative_motion: "摄影机环绕人物",
      },
    };
    expect(readReplicaPromptShots([shot])).toEqual([shot]);
  });

  it("一致性问题只保留安全的字符串字段", () => {
    const issue = {
      code: "MOTION_CONFLICT",
      shot_id: "s1",
      message: "人物运动状态与动作矛盾",
    };
    expect(
      readShotConsistencyIssues([
        issue,
        null,
        { code: "BAD", message: {} },
        { code: "BAD", message: "", shot_id: "s2" },
      ]),
    ).toEqual([issue]);
  });

  it("保存被拒绝时保留具体分镜问题供编辑器展示", async () => {
    const issue = {
      code: "MOTION_CONFLICT",
      shot_id: "s1",
      message: "人物运动状态与动作矛盾",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 422,
        json: async () => ({
          detail: {
            code: "SHOT_CARD_INCONSISTENT",
            message: "请修正分镜后保存",
            issues: [issue],
          },
        }),
      }),
    );
    await expect(saveShotCards("analysis-1", [])).rejects.toMatchObject({
      code: "SHOT_CARD_INCONSISTENT",
      consistencyIssues: [issue],
    });
  });
});

describe("长视频历史账号查询", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("不需要项目 ID 即可请求当前账号历史，并保留项目查询兼容入口", async () => {
    const items = [{ id: "saved-version", project_id: "saved-project" }];
    const fetcher = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ items }),
    });
    vi.stubGlobal("fetch", fetcher);
    await expect(fetchReplicaPromptHistory()).resolves.toEqual(items);
    expect(fetcher.mock.calls[0][0]).toContain(
      "/api/replica-prompt/versions?limit=30",
    );
    await expect(fetchReplicaPromptHistory("project/one", 5)).resolves.toEqual(
      items,
    );
    expect(fetcher.mock.calls[1][0]).toContain(
      "/api/projects/project%2Fone/replica-prompt/versions?limit=5",
    );
  });

  it("分镜只保留白名单的正确类型字段且不补造缺失内容", () => {
    expect(
      readReplicaPromptShots([
        null,
        {},
        {
          " shot_id\n": "s1",
          " subject ": "讲解者",
          action: { text: "错误类型" },
          scene: ["错误类型"],
          spoken_text: false,
          person_count: 1.5,
          unknown: "不应透传",
        },
        { start_time: 0, end_time: 3.5 },
        { composition: "人物居中", person_count: 0 },
      ]),
    ).toEqual([
      { shot_id: "s1", subject: "讲解者" },
      { start_time: 0, end_time: 3.5 },
      { composition: "人物居中", person_count: 0 },
    ]);
  });

  it.each([
    Number.NaN,
    Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY,
    true,
    false,
  ])("分镜数值 %s 不作为时间或人数透传", (value) => {
    expect(
      readReplicaPromptShots([
        {
          subject: "讲解者",
          start_time: value,
          end_time: value,
          person_count: value,
        },
      ]),
    ).toEqual([{ subject: "讲解者" }]);
  });

  it("编号、人数或不完整/逆序/负数时间不能独立代表有效分镜", () => {
    expect(
      readReplicaPromptShots([
        { shot_id: "s1" },
        { person_count: 1 },
        { subject: " " },
        { start_time: 0 },
        { end_time: 60 },
        { start_time: -1, end_time: 1 },
        { start_time: 2, end_time: 1 },
        { start_time: 0, end_time: 0 },
      ]),
    ).toEqual([]);
  });
});

describe("长视频口播运行时规范化", () => {
  it("只保留非空字符串正文并trim键，保留原文和可选时间", () => {
    expect(
      readReplicaPromptSpokenScript([
        null,
        7,
        [],
        {},
        { text: " \n" },
        { text: {} },
        { text: ["数组正文"] },
        {
          " text\n": "  原文保留空格  ",
          " start_time ": 0,
          end_time: 2.5,
          extra: "舍弃",
        },
        { text: "缺时间正文" },
        { text: "时间漂移正文", start_time: 8, end_time: 3 },
      ]),
    ).toEqual([
      { text: "  原文保留空格  ", start_time: 0, end_time: 2.5 },
      { text: "缺时间正文", start_time: null, end_time: null },
      { text: "时间漂移正文", start_time: 8, end_time: 3 },
    ]);
  });

  it("口播的非有限数值、布尔、字符串或对象时间转为未知且不丢正文", () => {
    for (const time of [
      Number.NaN,
      Number.POSITIVE_INFINITY,
      Number.NEGATIVE_INFINITY,
      true,
      false,
      "3",
      { toString: null },
      [],
    ]) {
      expect(
        readReplicaPromptSpokenScript([
          { text: "有效正文", start_time: time, end_time: time },
        ]),
      ).toEqual([{ text: "有效正文", start_time: null, end_time: null }]);
    }
  });

  it("缺失或非数组口播变为空列表", () => {
    for (const value of [undefined, null, {}, "口播", 7, false]) {
      expect(readReplicaPromptSpokenScript(value)).toEqual([]);
    }
  });
});

describe("素材持久缓存", () => {
  afterEach(() => {
    setCustomerSessionToken(null);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  async function cacheFixture() {
    const entries = new Map<string, Response>();
    const cache = {
      keys: async () => [...entries.keys()].map((key) => new Request(key)),
      match: async (key: RequestInfo) =>
        entries.get(typeof key === "string" ? key : key.url)?.clone(),
      put: vi.fn(async (key: RequestInfo, value: Response) => {
        entries.set(typeof key === "string" ? key : key.url, value.clone());
      }),
      delete: async (key: RequestInfo) =>
        entries.delete(typeof key === "string" ? key : key.url),
    };
    const tails = new Map<string, Promise<unknown>>();
    vi.stubGlobal("navigator", {
      locks: {
        request: async (
          name: string,
          options: unknown,
          callback?: () => Promise<unknown>,
        ) => {
          const action = callback ?? (options as () => Promise<unknown>);
          const next = (tails.get(name) ?? Promise.resolve()).then(action);
          tails.set(
            name,
            next.catch(() => undefined),
          );
          return next;
        },
      },
    });
    vi.stubGlobal("caches", { open: vi.fn(async () => cache) });
    vi.stubGlobal("crypto", webcrypto);
    let blobId = 0;
    const create = vi.fn(() => `blob:material-${++blobId}`);
    const revoke = vi.fn();
    const NativeURL = URL;
    vi.stubGlobal(
      "URL",
      class extends NativeURL {
        static createObjectURL = create;
        static revokeObjectURL = revoke;
      },
    );
    const content = new Uint8Array([1, 2, 3, 4]);
    const sha = Array.from(
      new Uint8Array(await webcrypto.subtle.digest("SHA-256", content)),
    )
      .map((value) => value.toString(16).padStart(2, "0"))
      .join("");
    const metadata = {
      id: "asset",
      sha256: sha,
      size_bytes: content.length,
      content_type: "video/mp4",
    };
    const media = vi.fn(
      async () =>
        new Response(content, { headers: { "Content-Type": "video/mp4" } }),
    );
    const fetcher = vi.fn(async (url: RequestInfo | URL) => {
      if (String(url).endsWith("/download-url"))
        return Response.json({
          url: "https://media.example/video?secret-signature=private",
        });
      if (String(url).includes("/api/assets/")) return Response.json(metadata);
      return media();
    });
    vi.stubGlobal("fetch", fetcher);
    setCustomerSessionToken("test-cache-session");
    return {
      entries,
      cache,
      create,
      revoke,
      metadata,
      content,
      media,
      fetcher,
    };
  }

  it("首轮仅在线预览，主动填充后每次鉴权并独立释放 Blob URL", async () => {
    const fixture = await cacheFixture();
    const online = await getMaterialCachedPreview("user", "asset");
    expect(online.cached).toBe(false);
    expect(fixture.media).not.toHaveBeenCalled();
    const populated = await getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const cached = await getMaterialCachedPreview("user", "asset");
    expect(populated.cached).toBe(true);
    expect(cached.cached).toBe(true);
    expect(cached.url).not.toBe(populated.url);
    expect(fixture.media).toHaveBeenCalledOnce();
    expect(
      fixture.fetcher.mock.calls.filter(([url]) =>
        String(url).endsWith("/download-url"),
      ),
    ).toHaveLength(3);
    expect([...fixture.entries.keys()].join(" ")).not.toMatch(
      /private|test-cache-session|secret-signature/,
    );
    populated.release();
    populated.release();
    cached.release();
    expect(fixture.revoke).toHaveBeenCalledTimes(2);
    expect(await getMaterialCacheUsage("user")).toMatchObject({
      bytes: 4,
      limitBytes: 256 * 1024 * 1024,
      available: true,
    });
    await evictMaterialCachedPreview("user", "asset");
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
    await clearMaterialCache("user");
  });

  it("隔离用户、API来源和素材内容版本，清理仅当前用户", async () => {
    const f = await cacheFixture();
    (
      await getMaterialCachedPreview("first", "asset", { populate: true })
    ).release();
    expect((await getMaterialCachedPreview("second", "asset")).cached).toBe(
      false,
    );
    (
      await getMaterialCachedPreview("second", "asset", { populate: true })
    ).release();
    await clearMaterialCache("first");
    expect((await getMaterialCacheUsage("first")).bytes).toBe(0);
    expect((await getMaterialCacheUsage("second")).bytes).toBe(4);
    vi.stubEnv("VITE_API_BASE_URL", "https://other-api.example");
    expect((await getMaterialCachedPreview("second", "asset")).cached).toBe(
      false,
    );
    vi.stubEnv("VITE_API_BASE_URL", "http://127.0.0.1:8000");
    f.metadata.sha256 = "f".repeat(64);
    expect((await getMaterialCachedPreview("second", "asset")).cached).toBe(
      false,
    );
    expect(f.media).toHaveBeenCalledTimes(2);
  });

  it.each([401, 403, 404, 500])(
    "缓存命中时鉴权HTTP %s仍拒绝旧字节",
    async (status) => {
      const f = await cacheFixture();
      (
        await getMaterialCachedPreview("user", "asset", { populate: true })
      ).release();
      f.fetcher.mockResolvedValueOnce(
        Response.json(
          { detail: { code: "FORBIDDEN", message: "denied" } },
          { status },
        ),
      );
      await expect(getMaterialCachedPreview("user", "asset")).rejects.toThrow();
      expect(f.create).toHaveBeenCalledOnce();
    },
  );

  it.each(["sha", "size", "mime", "stream"])(
    "拒绝损坏%s且不存入持久缓存",
    async (failure) => {
      const f = await cacheFixture();
      if (failure === "sha") f.metadata.sha256 = "0".repeat(64);
      if (failure === "size") f.metadata.size_bytes = 5;
      if (failure === "mime")
        f.media.mockResolvedValueOnce(
          new Response(f.content, { headers: { "Content-Type": "text/html" } }),
        );
      if (failure === "stream")
        f.media.mockResolvedValueOnce(
          new Response(new Uint8Array(5), {
            headers: { "Content-Type": "video/mp4" },
          }),
        );
      const result = await getMaterialCachedPreview("user", "asset", {
        populate: true,
      });
      expect(result.cached).toBe(false);
      expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
    },
  );

  it("缓存磁盘内容损坏则删除且回退在线", async () => {
    const f = await cacheFixture();
    (
      await getMaterialCachedPreview("user", "asset", { populate: true })
    ).release();
    const key = [...f.entries.keys()].find((value) =>
      value.includes("/media/"),
    );
    expect(key).toBeDefined();
    f.entries.set(
      key as string,
      new Response(new Uint8Array([9, 9, 9, 9]), {
        headers: { "Content-Type": "video/mp4" },
      }),
    );
    expect((await getMaterialCachedPreview("user", "asset")).cached).toBe(
      false,
    );
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("同账号重新登录拒绝旧会话迟到数据", async () => {
    const f = await cacheFixture();
    let resolve!: (response: Response) => void;
    f.media.mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const rejected = expect(pending).rejects.toThrow("会话");
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledOnce());
    setCustomerSessionToken("test-cache-session");
    resolve(
      new Response(f.content, { headers: { "Content-Type": "video/mp4" } }),
    );
    await rejected;
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
    expect(f.create).not.toHaveBeenCalled();
  });

  it.each(["clear", "evict", "abort"])("%s阻止在途下载写回", async (action) => {
    const f = await cacheFixture();
    const controller = new AbortController();
    let resolve!: (response: Response) => void;
    f.media.mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
      signal: controller.signal,
    });
    const rejected = expect(pending).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledOnce());
    if (action === "clear") await clearMaterialCache("user");
    else if (action === "evict")
      await evictMaterialCachedPreview("user", "asset");
    else controller.abort();
    resolve(
      new Response(f.content, { headers: { "Content-Type": "video/mp4" } }),
    );
    await rejected;
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("同一素材并发填充只下载一次，取消一名调用者不影响另一名", async () => {
    const f = await cacheFixture();
    const controller = new AbortController();
    let resolve!: (response: Response) => void;
    f.media.mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const first = getMaterialCachedPreview("user", "asset", {
      populate: true,
      signal: controller.signal,
    });
    const second = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const rejected = expect(first).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.waitFor(() =>
      expect(
        f.fetcher.mock.calls.filter(([url]) =>
          String(url).includes("/api/assets/"),
        ),
      ).toHaveLength(4),
    );
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledOnce());
    controller.abort();
    resolve(
      new Response(f.content, { headers: { "Content-Type": "video/mp4" } }),
    );
    await rejected;
    const result = await second;
    expect(result.cached).toBe(true);
    result.release();
    expect(f.media).toHaveBeenCalledOnce();
  });

  it("无WebLocks或CacheStorage时只返回在线预览", async () => {
    const f = await cacheFixture();
    vi.stubGlobal("navigator", {});
    expect(
      (await getMaterialCachedPreview("user", "asset", { populate: true }))
        .cached,
    ).toBe(false);
    expect(await getMaterialCacheUsage("user")).toMatchObject({
      available: false,
      bytes: 0,
    });
    expect(f.media).not.toHaveBeenCalled();
    await clearMaterialCache("user");
  });

  it("配额异常或超50MiB文件回退在线播放", async () => {
    const f = await cacheFixture();
    f.cache.put.mockRejectedValueOnce(
      new DOMException("full", "QuotaExceededError"),
    );
    expect(
      (await getMaterialCachedPreview("user", "asset", { populate: true }))
        .cached,
    ).toBe(false);
    f.metadata.size_bytes = 50 * 1024 * 1024 + 1;
    expect(
      (await getMaterialCachedPreview("user", "asset", { populate: true }))
        .cached,
    ).toBe(false);
    expect(f.media).toHaveBeenCalledOnce();
  });

  it("其他标签更新持久清理代数后，旧填充不可复活", async () => {
    const f = await cacheFixture();
    (
      await getMaterialCachedPreview("user", "asset", { populate: true })
    ).release();
    const key = [...f.entries.keys()].find((value) =>
      value.includes("/media/"),
    ) as string;
    f.entries.delete(key);
    let resolve!: (response: Response) => void;
    f.media.mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const rejected = expect(pending).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledTimes(2));
    const stateKey = `${key.replace("/media/", "/state/").split("/asset/")[0]}/`;
    f.entries.set(
      stateKey,
      new Response(null, {
        headers: { "X-Material-Generation": "other-tab-clear" },
      }),
    );
    resolve(
      new Response(f.content, { headers: { "Content-Type": "video/mp4" } }),
    );
    await rejected;
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("授权元数据请求挂起时其他标签清理也使旧请求失效", async () => {
    const f = await cacheFixture();
    (
      await getMaterialCachedPreview("user", "asset", { populate: true })
    ).release();
    const key = [...f.entries.keys()].find((value) =>
      value.includes("/media/"),
    ) as string;
    let resolve!: (response: Response) => void;
    f.fetcher.mockResolvedValueOnce(
      Response.json({ url: "https://media.example/video" }),
    );
    f.fetcher.mockImplementationOnce(
      () =>
        new Promise<Response>((done) => {
          resolve = done;
        }),
    );
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const rejected = expect(pending).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.waitFor(() => expect(resolve).toBeDefined());
    const stateKey = `${key.replace("/media/", "/state/").split("/asset/")[0]}/`;
    f.entries.delete(key);
    f.entries.set(
      stateKey,
      new Response(null, {
        headers: { "X-Material-Generation": "other-tab-clear-before-metadata" },
      }),
    );
    resolve(Response.json(f.metadata));
    await rejected;
    expect(f.media).toHaveBeenCalledOnce();
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("清理发生在Cache.put等待期间仍删除迟到写入", async () => {
    const f = await cacheFixture();
    let finishPut!: () => void;
    const putReady = new Promise<void>((resolve) => {
      finishPut = resolve;
    });
    f.cache.put.mockImplementationOnce(async (key, response) => {
      await putReady;
      f.entries.set(typeof key === "string" ? key : key.url, response.clone());
    });
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    const rejected = expect(pending).rejects.toMatchObject({
      name: "AbortError",
    });
    await vi.waitFor(() => expect(f.cache.put).toHaveBeenCalledOnce());
    const clearing = clearMaterialCache("user");
    finishPut();
    await rejected;
    await clearing;
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("最多并发下载2个文件，精准evict不取消其他素材", async () => {
    const f = await cacheFixture();
    const resolvers: ((response: Response) => void)[] = [];
    f.media.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        }),
    );
    const first = getMaterialCachedPreview("user", "one", { populate: true });
    const rejected = expect(first).rejects.toMatchObject({
      name: "AbortError",
    });
    const second = getMaterialCachedPreview("user", "two", { populate: true });
    const third = getMaterialCachedPreview("user", "three", { populate: true });
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledTimes(2));
    await evictMaterialCachedPreview("user", "one");
    await rejected;
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledTimes(3));
    for (const resolve of resolvers)
      resolve(
        new Response(f.content, { headers: { "Content-Type": "video/mp4" } }),
      );
    const results = await Promise.all([second, third]);
    expect(results.every((result) => result.cached)).toBe(true);
    for (const result of results) result.release();
    expect((await getMaterialCacheUsage("user")).bytes).toBe(8);
  });

  it("流读取超时会取消读取且不留下缓存", async () => {
    const f = await cacheFixture();
    let expire: (() => void) | undefined;
    const schedule = window.setTimeout.bind(window);
    vi.spyOn(window, "setTimeout").mockImplementation((handler, timeout) => {
      if (timeout === 60_000 && typeof handler === "function")
        expire = () => handler();
      return schedule(handler, timeout) as unknown as ReturnType<
        typeof setTimeout
      >;
    });
    const cancel = vi.fn();
    f.media.mockResolvedValueOnce(
      new Response(new ReadableStream({ cancel }), {
        headers: { "Content-Type": "video/mp4" },
      }),
    );
    const pending = getMaterialCachedPreview("user", "asset", {
      populate: true,
    });
    await vi.waitFor(() => expect(f.media).toHaveBeenCalledOnce());
    // Trigger the configured 60-second download timeout without waiting a minute.
    expect(expire).toBeDefined();
    expire?.();
    expect((await pending).cached).toBe(false);
    expect(cancel).toHaveBeenCalledOnce();
    expect((await getMaterialCacheUsage("user")).bytes).toBe(0);
  });

  it("跨用户总容量按LRU淘汰，清理不删除其他产品缓存键", async () => {
    const f = await cacheFixture();
    (
      await getMaterialCachedPreview("user", "asset", { populate: true })
    ).release();
    const key = [...f.entries.keys()].find((value) =>
      value.includes("/media/"),
    ) as string;
    f.entries.clear();
    for (let index = 0; index < 6; index += 1) {
      const oldKey = key.replace("/user/asset/", `/other/old-${index}/`);
      f.entries.set(
        oldKey,
        new Response(null, {
          headers: {
            "Content-Length": String(50 * 1024 * 1024),
            "X-Material-Accessed": String(index),
          },
        }),
      );
    }
    f.entries.set("https://unrelated.example/other-app", new Response("keep"));
    (
      await getMaterialCachedPreview("user", "asset", { populate: true })
    ).release();
    const oldKeys = [...f.entries.keys()].filter((value) =>
      value.includes("/other/"),
    );
    expect(oldKeys).toHaveLength(5);
    expect(oldKeys.some((value) => value.includes("/old-0/"))).toBe(false);
    await clearMaterialCache("user");
    expect(f.entries.has("https://unrelated.example/other-app")).toBe(true);
    expect((await getMaterialCacheUsage("other")).bytes).toBe(
      250 * 1024 * 1024,
    );
  });
});

describe("批量素材预览授权", () => {
  afterEach(() => {
    setCustomerSessionToken(null);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  async function batchFixture(itemOverrides: Record<string, unknown> = {}) {
    const entries = new Map<string, Response>();
    const cache = {
      keys: async () => [...entries.keys()].map((key) => new Request(key)),
      match: async (key: RequestInfo) =>
        entries.get(typeof key === "string" ? key : key.url)?.clone(),
      put: vi.fn(async (key: RequestInfo, value: Response) => {
        entries.set(typeof key === "string" ? key : key.url, value.clone());
      }),
      delete: async (key: RequestInfo) =>
        entries.delete(typeof key === "string" ? key : key.url),
    };
    const tails = new Map<string, Promise<unknown>>();
    vi.stubGlobal("navigator", {
      locks: {
        request: async (
          name: string,
          options: unknown,
          callback?: () => Promise<unknown>,
        ) => {
          const action = callback ?? (options as () => Promise<unknown>);
          const next = (tails.get(name) ?? Promise.resolve()).then(action);
          tails.set(
            name,
            next.catch(() => undefined),
          );
          return next;
        },
      },
    });
    vi.stubGlobal("caches", { open: vi.fn(async () => cache) });
    vi.stubGlobal("crypto", webcrypto);
    let blobId = 0;
    const create = vi.fn(() => `blob:material-${++blobId}`);
    const revoke = vi.fn();
    const NativeURL = URL;
    vi.stubGlobal(
      "URL",
      class extends NativeURL {
        static createObjectURL = create;
        static revokeObjectURL = revoke;
      },
    );
    const content = new Uint8Array([5, 6, 7, 8]);
    const sha = Array.from(
      new Uint8Array(await webcrypto.subtle.digest("SHA-256", content)),
    )
      .map((value) => value.toString(16).padStart(2, "0"))
      .join("");
    const media = vi.fn(
      async () =>
        new Response(content, { headers: { "Content-Type": "image/png" } }),
    );
    const batchCalls: { asset_ids: string[] }[] = [];
    const fetcher = vi.fn(
      async (url: RequestInfo | URL, init?: RequestInit) => {
        if (String(url).endsWith("/api/assets/download-urls")) {
          batchCalls.push(JSON.parse(String(init?.body ?? "{}")));
          return Response.json({
            items: [
              {
                asset_id: "batch-a",
                url: "https://media.example/a?sig=1",
                sha256: sha,
                size_bytes: content.length,
                content_type: "image/png",
                error_code: null,
                ...itemOverrides,
              },
            ],
          });
        }
        return media();
      },
    );
    vi.stubGlobal("fetch", fetcher);
    setCustomerSessionToken("test-batch-session");
    return { batchCalls, create, fetcher, media, revoke, entries, sha };
  }

  it("一次批量授权返回在线预览，不再逐条请求授权与元数据", async () => {
    const f = await batchFixture();
    const results = await getMaterialCachedPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(Object.keys(results)).toEqual(["batch-a"]);
    expect(results["batch-a"]).toMatchObject({
      url: "https://media.example/a?sig=1",
      cached: false,
    });
    expect(f.batchCalls).toEqual([{ asset_ids: ["batch-a"] }]);
    // 批量通道替代逐瓦片请求：不得再出现单资产授权或元数据往返。
    expect(
      f.fetcher.mock.calls.filter(([url]) =>
        String(url).endsWith("/download-url"),
      ),
    ).toHaveLength(0);
    expect(f.media).not.toHaveBeenCalled();
  });

  it("重复 id 去重为一次批量请求", async () => {
    const f = await batchFixture();
    const results = await getMaterialCachedPreviews("user", [
      { id: "batch-a", populate: false },
      { id: "batch-a", populate: true },
    ]);
    expect(f.batchCalls).toEqual([{ asset_ids: ["batch-a"] }]);
    expect(Object.keys(results)).toEqual(["batch-a"]);
  });

  it("populate 图片写入本机缓存并可在下次命中", async () => {
    const f = await batchFixture();
    const first = await getMaterialCachedPreviews("user", [
      { id: "batch-a", populate: true },
    ]);
    expect(first["batch-a"].cached).toBe(true);
    expect(f.media).toHaveBeenCalledOnce();
    const second = await getMaterialCachedPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(second["batch-a"].cached).toBe(true);
    first["batch-a"].release();
    second["batch-a"].release();
  });

  it("授权失败的条目不出现在结果中，成功条目不受影响", async () => {
    const f = await batchFixture({ url: null, error_code: "ASSET_NOT_FOUND" });
    const results = await getMaterialCachedPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(results["batch-a"]).toBeUndefined();
    expect(f.media).not.toHaveBeenCalled();
  });

  it("空入参不发起任何请求", async () => {
    const f = await batchFixture();
    expect(await getMaterialCachedPreviews("user", [])).toEqual({});
    expect(f.fetcher).not.toHaveBeenCalled();
  });

  it("视频条目附带缩略图 URL，无缩略图条目不出现", async () => {
    await batchFixture({
      thumbnail_url: "https://media.example/a-thumb?sig=2",
    });
    const { previews, thumbnails } = await getMaterialBatchPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(thumbnails["batch-a"]).toBe("https://media.example/a-thumb?sig=2");
    expect(previews["batch-a"]).toMatchObject({
      url: "https://media.example/a?sig=1",
    });
    const plain = await batchFixture();
    expect(plain.batchCalls).toEqual([]);
    const again = await getMaterialBatchPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(again.thumbnails).toEqual({});
  });

  // 服务端两条授权通道都签发站内相对路径（rbac_routes 的 signed-objects）。
  // 桌面端页面 origin 是 tauri://，与 API origin 必然不同，相对地址会打到
  // 应用自身而不是后端——素材本体与视频缩略图都会退化成空预览框。
  it("批量授权的本体与缩略图地址按 API 地址绝对化", async () => {
    vi.stubEnv("VITE_API_BASE_URL", "https://studio.example.com/backend");
    await batchFixture({
      url: "/api/assets/signed-objects/a.png?expires=1&sig=1",
      thumbnail_url:
        "/api/assets/signed-objects/a.mp4.thumb.jpg?expires=1&sig=2",
    });
    const { previews, thumbnails } = await getMaterialBatchPreviews("user", [
      { id: "batch-a", populate: false },
    ]);
    expect(previews["batch-a"]).toMatchObject({
      url: "https://studio.example.com/backend/api/assets/signed-objects/a.png?expires=1&sig=1",
    });
    expect(thumbnails["batch-a"]).toBe(
      "https://studio.example.com/backend/api/assets/signed-objects/a.mp4.thumb.jpg?expires=1&sig=2",
    );
  });

  it.each(["单条", "批量"])(
    "%s预览在读取缓存期间取消时不再请求授权",
    async (mode) => {
      vi.stubGlobal("caches", undefined);
      const fetcher = vi.fn(async () => {
        throw new DOMException("已取消", "AbortError");
      });
      vi.stubGlobal("fetch", fetcher);
      const controller = new AbortController();
      const options = { signal: controller.signal };
      const pending =
        mode === "单条"
          ? getMaterialCachedPreview("user", "batch-a", options)
          : getMaterialBatchPreviews(
              "user",
              [{ id: "batch-a", populate: false }],
              options,
            );
      controller.abort();
      await expect(pending).rejects.toMatchObject({ name: "AbortError" });
      expect(fetcher).not.toHaveBeenCalled();
    },
  );

  it("中止信号取消批量请求", async () => {
    const f = await batchFixture();
    const controller = new AbortController();
    controller.abort();
    await expect(
      getMaterialCachedPreviews("user", [{ id: "batch-a", populate: false }], {
        signal: controller.signal,
      }),
    ).rejects.toThrow();
    expect(f.batchCalls).toHaveLength(0);
  });
});

describe("下载签名模块级缓存", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function grantFetcher(calls: string[]) {
    return vi.fn(async (url: RequestInfo | URL) => {
      calls.push(String(url));
      if (String(url).endsWith("/download-url"))
        return Response.json({ url: `https://media.example/${calls.length}` });
      throw new Error(`unexpected ${String(url)}`);
    });
  }

  it("12 分钟内复用同一签名，过期后重新授权", async () => {
    vi.useFakeTimers();
    const calls: string[] = [];
    vi.stubGlobal("fetch", grantFetcher(calls));
    setCustomerSessionToken("sig-cache-session");
    const first = await getAssetDownloadUrl("asset-a");
    const second = await getAssetDownloadUrl("asset-a");
    expect(second.url).toBe(first.url);
    expect(calls).toHaveLength(1);
    vi.advanceTimersByTime(13 * 60 * 1000);
    await getAssetDownloadUrl("asset-a");
    expect(calls).toHaveLength(2);
  });

  it("fresh 选项绕过缓存（素材持久缓存通道要求每次新授权）", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", grantFetcher(calls));
    setCustomerSessionToken("sig-cache-session");
    await getAssetDownloadUrl("asset-a");
    await getAssetDownloadUrl("asset-a", { fresh: true });
    expect(calls).toHaveLength(2);
  });

  it("不同资产互不串用", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", grantFetcher(calls));
    setCustomerSessionToken("sig-cache-session");
    await getAssetDownloadUrl("asset-a");
    await getAssetDownloadUrl("asset-b");
    expect(calls).toHaveLength(2);
  });
});

describe("扫码请求会话兼容", () => {
  afterEach(() => {
    setCustomerSessionToken(null);
    vi.unstubAllGlobals();
  });

  it.each(["web-session:qr-fixture", "desktop-qr-fixture"])(
    "%s 保留认证与扫码流取消信号",
    async (token) => {
      setInternalAccessToken(null);
      setCustomerSessionToken(token);
      const fetchMock = vi.fn().mockResolvedValue(new Response("{}"));
      vi.stubGlobal("fetch", fetchMock);
      const controller = new AbortController();
      await publishBrowserRequest("/api/studio/publish/browser/accounts", {
        signal: controller.signal,
      });
      const init = fetchMock.mock.calls[0][1] as RequestInit;
      const headers = new Headers(init.headers);
      expect(headers.get("Authorization")).toBe(`Bearer ${token}`);
      expect(headers.get("X-Customer-Web")).toBe(
        token.startsWith("web-session:") ? "1" : null,
      );
      expect(init.signal).toBe(controller.signal);
      controller.abort();
      expect(init.signal?.aborted).toBe(true);
      expect(init.cache).toBe("no-store");
    },
  );
});

describe("generation download media boundary", () => {
  afterEach(() => {
    nativeDownload.isTauri.mockReturnValue(false);
    vi.unstubAllGlobals();
  });

  function prepareDownload(
    blob: Blob,
    url = "https://provider.example/video.mp4",
  ) {
    nativeDownload.isTauri.mockReturnValue(true);
    nativeDownload.invoke
      .mockReset()
      .mockImplementation(async (command) =>
        command === "choose_video_download"
          ? { download_id: "boundary-1", path: "C:\\Downloads\\video.mp4" }
          : undefined,
      );
    let completed = () => {};
    nativeDownload.listen.mockImplementation(async (_event, callback) => {
      completed = () =>
        callback({
          payload: {
            download_id: "boundary-1",
            success: true,
            path: "C:\\Downloads\\video.mp4",
            error: null,
          },
        });
      return vi.fn();
    });
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce({ ok: true, json: async () => ({ url }) })
        .mockResolvedValueOnce({ ok: true, blob: async () => blob }),
    );
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn(() => "blob:test"),
      revokeObjectURL: vi.fn(),
    });
    return vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => completed());
  }

  // Only a container-header fixture; these tests do not assert decodability.
  const container = Uint8Array.from([
    0, 0, 0, 24, 102, 116, 121, 112, 105, 115, 111, 109, 0, 0, 0, 0, 105, 115,
    111, 109, 109, 112, 52, 50, 0, 0, 0, 9, 109, 100, 97, 116, 0,
  ]);
  const imageContainer = container.slice();
  for (const offset of [8, 16, 20])
    imageContainer.set([104, 101, 105, 99], offset);

  it.each([
    ["HTTP 200 HTML error", "text/html", "<html>Expired token</html>"],
    ["JSON error", "application/json", '{"error":"expired"}'],
    ["HTML disguised as MP4", "video/mp4", "<html>Expired token</html>"],
    [
      "HTML with generic MIME",
      "application/octet-stream",
      "<html>Expired token</html>",
    ],
    ["empty file", "video/mp4", ""],
    ["truncated file-type box", "video/mp4", container.slice(0, 20)],
    ["unsupported image container", "video/mp4", imageContainer],
  ])(
    "rejects %s without saving it as a video",
    async (_name, mime, content) => {
      const click = prepareDownload(
        new Blob([content], { type: mime as string }),
      );

      await expect(
        downloadGenerationTaskResult("task-boundary", "video.mp4"),
      ).rejects.toThrow("不是有效的 MP4");
      expect(click).not.toHaveBeenCalled();
      expect(nativeDownload.invoke).toHaveBeenCalledWith(
        "cancel_video_download",
        { downloadId: "boundary-1" },
      );
      expect(nativeDownload.invoke).not.toHaveBeenCalledWith(
        "start_video_download",
        expect.anything(),
      );
      expect(URL.createObjectURL).not.toHaveBeenCalled();
    },
  );

  it.each([
    "video/mp4",
    "application/mp4",
    "application/octet-stream",
    "",
    "VIDEO/MP4; charset=binary",
  ])(
    "allows an MP4 container with MIME %s and awaits native save confirmation",
    async (type) => {
      prepareDownload(new Blob([container], { type }));
      await expect(
        downloadGenerationTaskResult("task-boundary", "video.mp4"),
      ).resolves.toMatchObject({ status: "saved" });
      expect(nativeDownload.invoke).not.toHaveBeenCalledWith(
        "cancel_video_download",
        expect.anything(),
      );
      expect(URL.revokeObjectURL).toHaveBeenCalledOnce();
    },
  );

  it("rejects inline base64 that decodes to an error page", async () => {
    prepareDownload(
      new Blob(),
      `data:video/mp4;base64,${btoa("<html>Expired token</html>")}`,
    );
    await expect(
      downloadGenerationTaskResult("task-boundary", "video.mp4"),
    ).rejects.toThrow("内联视频数据无效");
    expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(nativeDownload.invoke).toHaveBeenCalledWith(
      "cancel_video_download",
      { downloadId: "boundary-1" },
    );
  });
});

describe("爆款列表 API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("将分页游标编码到查询参数并保持 GET 请求", async () => {
    const page = {
      platform: "douyin",
      sort: "latest",
      categories: [],
      items: [],
      hasMore: false,
      nextCursor: null,
      total: 0,
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => page,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      listViralVideos("douyin", "latest", {
        limit: 12,
        cursor: "page/2+=",
      }),
    ).resolves.toEqual(page);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/viral/videos?platform=douyin&sort=latest&limit=12&cursor=page%2F2%2B%3D",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("提交链接和用途到受限时长的解析接口", async () => {
    const body = {
      item: { platform: "douyin", videoId: "source-1" },
      importIdempotencyKey: "stable-import-key",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => body,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      resolveViralLink("https://v.douyin.com/share/", "replica", "resolve-key"),
    ).resolves.toEqual(body);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/viral/link-resolutions",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          url: "https://v.douyin.com/share/",
          purpose: "replica",
        }),
        signal: expect.any(AbortSignal),
      }),
    );
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(new Headers(init.headers).get("Idempotency-Key")).toBe(
      "resolve-key",
    );
  });
});

describe("爆款源站直链 API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("默认幂等键按平台+视频确定性派生：连点重试复用同一键", async () => {
    const body = {
      platform: "douyin",
      videoId: "vid-1",
      fullUrl: "https://cdn.example.com/v.mp4",
      decodeKey: null,
      contentType: "video/mp4",
      expiresAt: "2026-11-13T00:00:00+08:00",
      billing: { charged: 1, unit: "次" },
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => body,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchViralVideoSource("douyin", "vid-1")).resolves.toEqual(
      body,
    );
    await expect(fetchViralVideoSource("douyin", "vid-1")).resolves.toEqual(
      body,
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const keys = fetchMock.mock.calls.map((call) =>
      new Headers((call[1] as RequestInit).headers).get("Idempotency-Key"),
    );
    expect(keys[0]).toBe("viral-source-douyin-vid-1");
    expect(keys[1]).toBe(keys[0]);
    // 不同视频派生不同键，互不串账。
    await expect(fetchViralVideoSource("douyin", "vid-2")).resolves.toEqual(
      body,
    );
    const third = fetchMock.mock.calls[2]?.[1] as RequestInit;
    expect(new Headers(third.headers).get("Idempotency-Key")).toBe(
      "viral-source-douyin-vid-2",
    );
  });

  it("显式传入的幂等键优先于默认派生", async () => {
    const body = {
      platform: "douyin",
      videoId: "vid-1",
      fullUrl: "https://cdn.example.com/v.mp4",
      decodeKey: null,
      contentType: "video/mp4",
      expiresAt: "2026-11-13T00:00:00+08:00",
      billing: { charged: 1, unit: "次" },
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => body,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      fetchViralVideoSource("douyin", "vid-1", "explicit-key"),
    ).resolves.toEqual(body);
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(new Headers(init.headers).get("Idempotency-Key")).toBe(
      "explicit-key",
    );
  });
});

describe("素材库 API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("使用服务端分页筛选并提交素材管理动作", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ items: [], page: 2, page_size: 6, total: 8 }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await listMaterials({ mediaType: "audio", page: 2, pageSize: 6 });
    await updateMaterial("asset:audio 1", { title: "新名称" });
    await hideMaterial("asset:audio 1");

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/studio/materials?media_type=audio&page=2&page_size=6",
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "http://127.0.0.1:8000/api/studio/materials/asset%3Aaudio%201",
    );
    expect(fetchMock.mock.calls[1]?.[1]).toEqual(
      expect.objectContaining({ method: "PATCH", body: '{"title":"新名称"}' }),
    );
    expect(fetchMock.mock.calls[2]?.[1]).toEqual(
      expect.objectContaining({ method: "DELETE" }),
    );
  });

  it("通过授权下载地址启动素材下载且不把文件整体读入内存", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ url: "http://127.0.0.1:8000/api/assets/signed" }),
    });
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    vi.stubGlobal("fetch", fetchMock);

    await downloadMaterialAsset("asset 1", "庭院.png");

    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/assets/asset%201/download-url",
      expect.objectContaining({ method: "POST" }),
    );
    expect(click).toHaveBeenCalledOnce();
    click.mockRestore();
  });
  it.each([
    getAssetDownloadUrl,
    getCachedCharacterAssetUrl,
    // 成片下载/播放走同一个 download-url 端点，绝对化口径必须一致：
    // 生成记录详情页的播放器 src 直接吃这个返回值。
    getGenerationResultDownloadUrl,
  ])(
    "resolves signed media through the configured API proxy",
    async (readUrl) => {
      vi.stubEnv("VITE_API_BASE_URL", "https://studio.example.com/backend");
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue({
          ok: true,
          json: async () => ({
            url: "/api/assets/signed-objects/test.png?expires=1&sig=test",
          }),
        }),
      );
      expect((await readUrl("asset-1")).url).toBe(
        "https://studio.example.com/backend/api/assets/signed-objects/test.png?expires=1&sig=test",
      );
    },
  );

  it("成片在线播放地址按 API 地址绝对化", async () => {
    vi.stubEnv("VITE_API_BASE_URL", "https://studio.example.com/backend");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          url: "/api/assets/signed-objects/result.mp4?expires=1&sig=test",
        }),
      }),
    );
    expect(await createGenerationResultPreviewUrl("asset-1")).toBe(
      "https://studio.example.com/backend/api/assets/signed-objects/result.mp4?expires=1&sig=test",
    );
  });

  it("按扩展名规范化上传类型并完成素材上传", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          material_id: "asset:image-1",
          asset_id: "image-1",
          storage_key: "materials/user/image-1/original.jpg",
          method: "PUT",
          url: "https://storage.test/upload",
          headers: { "Content-Type": "image/jpeg" },
          expires_at: "2030-01-01T00:00:00Z",
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "asset:image-1", status: "ready" }),
      });
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["image"], "房屋.JPEG", {
      type: "application/octet-stream",
    });

    const intent = await createMaterialUploadIntent(file);
    await completeMaterialUpload(intent.asset_id);

    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual(
      expect.objectContaining({
        filename: "房屋.JPEG",
        content_type: "image/jpeg",
        size_bytes: 5,
      }),
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "http://127.0.0.1:8000/api/studio/materials/uploads/image-1/complete",
    );
  });

  it.each([
    ["m4a", "audio/mp4"],
    ["wav", "audio/wav"],
    ["wma", "audio/x-ms-wma"],
    ["wmv", "video/x-ms-wmv"],
    ["aac", "audio/aac"],
    ["flac", "audio/flac"],
    ["ogg", "audio/ogg"],
    ["opus", "audio/ogg"],
    ["aiff", "audio/aiff"],
    ["aif", "audio/aiff"],
    ["amr", "audio/amr"],
  ])("按扩展名规范化 %s 声音样本 MIME", async (extension, contentType) => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ asset_id: "audio-1" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    await createMaterialUploadIntent(
      new File(["sample"], `声音.${extension.toUpperCase()}`, {
        type: "application/octet-stream",
      }),
      { audioPurpose: "voice_clone" },
    );
    expect(
      JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)),
    ).toMatchObject({
      content_type: contentType,
      audio_purpose: "voice_clone",
    });
    expect(
      JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)),
    ).not.toHaveProperty("duration_seconds");
  });

  it("取消完成素材请求时中止底层 fetch 而不误报超时", async () => {
    let requestSignal: AbortSignal | undefined;
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => {
      requestSignal = init?.signal ?? undefined;
      return new Promise<Response>((_resolve, reject) => {
        requestSignal?.addEventListener("abort", () => {
          reject(new DOMException("Aborted", "AbortError"));
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const controller = new AbortController();

    const request = completeMaterialUpload("image-1", controller.signal);
    controller.abort();

    await expect(request).rejects.toMatchObject({ name: "AbortError" });
    expect(requestSignal?.aborted).toBe(true);
  });

  it("音频上传意图携带用途与浏览器读取的时长", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        upload_required: true,
        material_id: "asset:audio-1",
        asset_id: "audio-1",
        storage_key: null,
        method: "PUT",
        url: "https://storage.test/audio",
        headers: { "Content-Type": "audio/mpeg" },
        expires_at: "2030-01-01T00:00:00Z",
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await createMaterialUploadIntent(
      new File(["ID3audio"], "完整口播.mp3", { type: "audio/mpeg" }),
      { audioPurpose: "oral_audio", durationSeconds: 42 },
    );

    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual(
      expect.objectContaining({
        audio_purpose: "oral_audio",
        duration_seconds: 42,
      }),
    );
  });

  it("复用带本地鉴权和进度处理的上传通道", async () => {
    class MaterialUploadRequest {
      static latest: MaterialUploadRequest | null = null;
      headers = new Map<string, string>();
      onerror: (() => void) | null = null;
      onload: (() => void) | null = null;
      ontimeout: (() => void) | null = null;
      status = 204;
      timeout = 0;
      upload: { onprogress: ((event: ProgressEvent) => void) | null } = {
        onprogress: null,
      };

      constructor() {
        MaterialUploadRequest.latest = this;
      }
      open() {}
      setRequestHeader(name: string, value: string) {
        this.headers.set(name, value);
      }
      send() {
        this.upload.onprogress?.({
          lengthComputable: true,
          loaded: 3,
          total: 3,
        } as ProgressEvent);
        this.onload?.();
      }
    }
    vi.stubGlobal("XMLHttpRequest", MaterialUploadRequest);
    const progress = vi.fn();

    await uploadMaterial(
      {
        upload_required: true,
        material_id: "asset:audio-1",
        asset_id: "audio-1",
        storage_key: null,
        method: "PUT",
        url: "http://127.0.0.1:8000/api/studio/materials/uploads/audio-1/content",
        headers: { "Content-Type": "audio/mpeg" },
        expires_at: "2030-01-01T00:00:00Z",
      },
      new File(["ID3"], "voice.mp3", { type: "audio/mpeg" }),
      progress,
    );

    expect(progress).toHaveBeenLastCalledWith(100);
    expect(MaterialUploadRequest.latest?.headers.get("Content-Type")).toBe(
      "audio/mpeg",
    );
  });
});

describe("人物库 API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("使用服务端查询和不透明游标读取下一页", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ items: [], next_cursor: "next-cursor" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await listSimpleCharacterLibraryPage({
      limit: 12,
      cursor: "cursor/value",
      query: "林 夏",
    });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/simple-characters/library?limit=12&cursor=cursor%2Fvalue&query=%E6%9E%97+%E5%A4%8F",
    );
  });

  it("场景造型按人物使用 limit 和 offset 分页", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ items: [], total: 13, limit: 12, offset: 12 }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await listCharacterSceneLooksPage("person 1", { limit: 12, offset: 12 });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/simple-characters/identities/person%201/scene-looks?limit=12&offset=12",
    );
  });
});

describe("人物 IP 口播资产 API", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("按人物读取分身和声音记录", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => [] })
      .mockResolvedValueOnce({ ok: true, json: async () => [] });
    vi.stubGlobal("fetch", fetchMock);

    await listOralAvatars("person 1");
    await listOralVoices("person 1");

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/avatars?identity_id=person%201",
    );
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/voices?identity_id=person%201",
    );
  });

  it("口播分身与声音按名称搜索、改名只提交名称", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => [] });
    vi.stubGlobal("fetch", fetchMock);

    await listOralAvatars("p1", "  张工 讲解 ");
    await listOralVoices("p1", "   ");
    await renameOralAvatar("avatar 1", "新分身");
    await renameOralVoice("voice-1", "新声音");

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/avatars?identity_id=p1&q=%E5%BC%A0%E5%B7%A5%20%E8%AE%B2%E8%A7%A3",
    );
    // 空白搜索词等同于不搜索，URL 与原列表请求一致。
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/voices?identity_id=p1",
    );
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/avatars/avatar%201",
    );
    expect(fetchMock.mock.calls[2]?.[1]?.method).toBe("PATCH");
    expect(JSON.parse(String(fetchMock.mock.calls[2]?.[1]?.body))).toEqual({
      title: "新分身",
    });
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/voices/voice-1",
    );
  });

  it("口播任务使用独立 limit 和 offset 历史范围", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ items: [], total: 21, limit: 20, offset: 20 }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await listOralTasksPage({ limit: 20, offset: 20 });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/tasks?limit=20&offset=20",
    );
  });

  it("口播成片直链通过当前会话按原生任务 ID 发起无请求体 POST", async () => {
    const link = { url: "https://example.invalid/video.mp4" };
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
      Response.json(link),
    );
    vi.stubGlobal("fetch", fetchMock);
    const token = crypto.randomUUID();
    const detach = attachCustomerSessionToken(token);
    try {
      await expect(getOralResultLink("oral 1")).resolves.toEqual(link);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0];
      expect(new URL(url).pathname).toBe(
        "/api/oral/tasks/oral%201/result-link",
      );
      expect(init.method).toBe("POST");
      expect(init.body).toBeUndefined();
      expect(new Headers(init.headers).get("Authorization")).toBe(
        `Bearer ${token}`,
      );
    } finally {
      detach();
      vi.unstubAllGlobals();
    }
  });

  it("口播详情按编码后的原生任务 ID 读取", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "oral 1", status: "SUCCEEDED" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await getOralTask("oral 1");

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/tasks/oral%201",
    );
  });

  it("先存证授权，再带 consent_id 提交分身和声音克隆", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "consent-avatar" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "avatar-1", status: "RUNNING" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "consent-voice" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "voice-1", status: "RUNNING" }),
      });
    vi.stubGlobal("fetch", fetchMock);

    const avatarConsent = await createOralConsent({
      identityId: "person-1",
      sourceAssetId: "scene-1",
      purpose: "AVATAR",
    });
    await createOralAvatarClone({
      identityId: "person-1",
      title: "庭院讲解分身",
      sourceAssetId: "scene-1",
      sourceKind: "VIDEO",
      consentId: avatarConsent.id,
      idempotencyKey: "avatar-clone-key",
    });
    const voiceConsent = await createOralConsent({
      identityId: "person-1",
      sourceAssetId: "audio-1",
      purpose: "VOICE",
    });
    await createOralVoiceClone({
      identityId: "person-1",
      title: "张工音色",
      sourceAssetId: "audio-1",
      consentId: voiceConsent.id,
      idempotencyKey: "voice-clone-key",
    });

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/consents",
    );
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual({
      identity_id: "person-1",
      source_asset_id: "scene-1",
      purpose: "AVATAR",
    });
    expect(fetchMock.mock.calls[1]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/avatars",
    );
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({
      identity_id: "person-1",
      title: "庭院讲解分身",
      source_asset_id: "scene-1",
      source_kind: "VIDEO",
      consent_id: "consent-avatar",
      idempotency_key: "avatar-clone-key",
    });
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/consents",
    );
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      "http://127.0.0.1:8000/api/oral/voices",
    );
    expect(JSON.parse(String(fetchMock.mock.calls[3]?.[1]?.body))).toEqual({
      identity_id: "person-1",
      title: "张工音色",
      source_asset_id: "audio-1",
      consent_id: "consent-voice",
      idempotency_key: "voice-clone-key",
    });
  });

  it("显式确认 READY 声音", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "voice-1", status: "READY", confirmed: true }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await confirmOralVoice("voice 1");

    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/oral/voices/voice%201/confirm",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("口播任务按选择序列化供应商原生字幕配置", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "oral-1", status: "QUEUED" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const common = {
      identityId: "person-1",
      avatarId: "avatar-1",
      voiceId: "voice-1",
      mode: "TTS" as const,
      title: "口播",
      scriptText: "文案",
    };

    await createOralTask({ ...common, idempotencyKey: "oral-key-off" });
    await createOralTask({
      ...common,
      subtitle: { st_show: true, st_font_size: 30 },
      idempotencyKey: "oral-key-on",
    });

    const disabledBody = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body));
    const enabledBody = JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body));
    expect(disabledBody.subtitle).toBeNull();
    expect(enabledBody.subtitle).toEqual({ st_show: true, st_font_size: 30 });
  });

  it("调用口播任务取消与归档重试合同", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "oral-1", status: "QUEUED" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await cancelOralTask("oral 1");
    await retryOralTaskArchive("oral 1");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "http://127.0.0.1:8000/api/oral/tasks/oral%201/cancel",
      "http://127.0.0.1:8000/api/oral/tasks/oral%201/archive-retry",
    ]);
    for (const call of fetchMock.mock.calls) {
      expect(call[1]).toEqual(expect.objectContaining({ method: "POST" }));
    }
  });

  it("保存人物 IP 定位合同", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ identity_id: "person-1" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const profile = {
      display_name: "张工",
      role: "乡墅项目经理",
      service_scope: "建房全流程",
      target_audience: "返乡建房家庭",
      expression_style: "专业直白",
    };

    await updateSimpleCharacterProfile("person-1", profile);

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://127.0.0.1:8000/api/simple-characters/identities/person-1/profile",
    );
    expect(JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body))).toEqual(
      profile,
    );
  });
});

describe("generation payload readers", () => {
  it("uses owner-scoped saved prompt and external quote endpoints", async () => {
    const version = { id: "saved-1" };
    const quote = {
      resolution: "2K",
      duration_seconds: 15,
      quantity: 4,
      unit_price_fen_per_second: 25,
      estimated_seconds: 60,
      estimated_price_fen: 1500,
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => version })
      .mockResolvedValueOnce({ ok: true, json: async () => [version] })
      .mockResolvedValueOnce({ ok: true, json: async () => version })
      .mockResolvedValueOnce({ ok: true, json: async () => quote });
    vi.stubGlobal("fetch", fetchMock);

    await saveGenerationPrompt("project 1", {
      name: "庭院推镜",
      prompt_text: "庭院日景，镜头缓慢推进。",
      base_prompt_version_id: "prompt-1",
    });
    await listSavedGenerationPrompts("project 1");
    await applySavedGenerationPrompt("project 1", "saved 1", "prompt-1");
    await expect(
      getGenerationPriceQuote({
        resolution: "2K",
        duration_seconds: 15,
        quantity: 4,
      }),
    ).resolves.toEqual(quote);

    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      "http://127.0.0.1:8000/api/projects/project%201/saved-prompts/saved%201/apply",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ base_prompt_version_id: "prompt-1" }),
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "http://127.0.0.1:8000/api/generation/price-quote?resolution=2K&duration_seconds=15&quantity=4",
      expect.any(Object),
    );
  });

  it("reads project appearance and reconstruction metadata compatibly", () => {
    const parsed = readFirstFrameCandidates({
      id: "first-frame-v1",
      project_id: "project-1",
      asset_id: "source-1",
      kind: "first_frame_candidates",
      version_number: 1,
      payload: {
        provider: "fake",
        model: "gpt-image-2",
        prompt: "完整人物重构",
        reconstruction_mode: "full_person_replace.v1",
        character_contract: { body_reconstruction: true },
        project_character_appearance_version_id: "appearance-v1",
        project_appearance: {
          category: "BUSINESS",
          scene: "商务会议室",
          subject: "企业负责人",
          outfit_description: "简洁商务休闲装",
          selection_reason: "按场景自动匹配",
        },
        candidates: [
          {
            asset_id: "first-frame-1",
            storage_key: "projects/project-1/first-frame-1.png",
            storage_uri: "cos://bucket/first-frame-1.png",
            sha256: "hash",
            size_bytes: 123,
            content_type: "image/png",
            quality: {
              passed: true,
              attempt: 2,
              issue_codes: [],
              inspection: { head_only_replacement_detected: false },
            },
          },
        ],
      },
      created_by_user_id: "employee-1",
      created_at: "2030-01-01T00:00:00Z",
    });

    expect(parsed?.reconstruction_mode).toBe("full_person_replace.v1");
    expect(parsed?.project_appearance?.category).toBe("BUSINESS");
    expect(parsed?.candidates[0]?.quality?.passed).toBe(true);
    expect(parsed?.candidates[0]?.quality?.attempt).toBe(2);
  });

  it("reads action-beat metadata while keeping the shots compatibility field", () => {
    const parsed = readAnalysisPayload({
      id: "analysis-v1",
      project_id: "project-1",
      asset_id: "video-1",
      kind: "analysis",
      version_number: 1,
      payload: {
        analysis: {
          summary: "连续镜头动作拆解",
          duration_seconds: 12,
          original_script: "",
          shots: [
            {
              shot_id: "S01",
              start_time: 0,
              end_time: 12,
              shot_type: "中景",
              composition: "人物居中",
              camera_motion: "固定",
              subject: "主讲人",
              action: "口播",
              scene: "室内",
              spoken_text: "",
              transition: "连续",
              segment_kind: "ACTION_BEAT",
              boundary_reason: "表达重点变化",
            },
          ],
        },
      },
      created_by_user_id: "employee-1",
      created_at: "2030-01-01T00:00:00Z",
    });

    expect(parsed?.shots[0]?.segment_kind).toBe("ACTION_BEAT");
    expect(parsed?.shots[0]?.boundary_reason).toBe("表达重点变化");
  });

  it("falls back to shot spoken text when original_script is an empty string", () => {
    // 已落库的空串拆解版本：空串不能直用，否则爆款复刻页文案栏空白。
    const parsed = readAnalysisPayload({
      id: "analysis-v1",
      project_id: "project-1",
      asset_id: "video-1",
      kind: "analysis",
      version_number: 1,
      payload: {
        analysis: {
          summary: "空原文但分段台词齐全",
          duration_seconds: 12,
          original_script: "",
          shots: [
            {
              shot_id: "S01",
              start_time: 0,
              end_time: 6,
              shot_type: "中景",
              composition: "人物居中",
              camera_motion: "固定",
              subject: "主讲人",
              action: "口播",
              scene: "室内",
              spoken_text: "这栋房子的采光设计非常好",
              transition: "连续",
              segment_kind: "ACTION_BEAT",
              boundary_reason: "表达重点变化",
            },
            {
              shot_id: "S02",
              start_time: 6,
              end_time: 12,
              shot_type: "近景",
              composition: "人物偏右",
              camera_motion: "固定",
              subject: "主讲人",
              action: "口播",
              scene: "室内",
              spoken_text: "下午三点还有阳光",
              transition: "连续",
              segment_kind: "ACTION_BEAT",
              boundary_reason: "表达重点变化",
            },
          ],
        },
      },
      created_by_user_id: "employee-1",
      created_at: "2030-01-01T00:00:00Z",
    });

    expect(parsed?.original_script).toBe(
      "这栋房子的采光设计非常好下午三点还有阳光",
    );
  });

  it("keeps a whitespace-only original_script from being displayed verbatim", () => {
    const parsed = readAnalysisPayload({
      id: "analysis-v1",
      project_id: "project-1",
      asset_id: "video-1",
      kind: "analysis",
      version_number: 1,
      payload: {
        analysis: {
          summary: "空白原文",
          duration_seconds: 12,
          original_script: "   ",
          shots: [
            {
              shot_id: "S01",
              start_time: 0,
              end_time: 12,
              shot_type: "中景",
              composition: "人物居中",
              camera_motion: "固定",
              subject: "主讲人",
              action: "口播",
              scene: "室内",
              spoken_text: "回填后的文案",
              transition: "连续",
            },
          ],
        },
      },
      created_by_user_id: "employee-1",
      created_at: "2030-01-01T00:00:00Z",
    });

    expect(parsed?.original_script).toBe("回填后的文案");
  });
});

describe("严格30秒成片交付", () => {
  afterEach(() => vi.unstubAllGlobals());

  const preparationRequired = () =>
    new Response(
      JSON.stringify({
        detail: {
          code: "RESULT_DURATION_PREPARATION_REQUIRED",
          message: "需先完成交付校验",
        },
      }),
      { status: 409, headers: { "Content-Type": "application/json" } },
    );

  it("预览先完成幂等校验并使用已归档资产，不重新生成", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(preparationRequired())
      .mockResolvedValueOnce(
        Response.json({ id: "task-30", result_asset_id: "strict-asset" }),
      )
      .mockResolvedValueOnce(
        Response.json({ url: "https://cdn.example/strict-30.mp4" }),
      );
    vi.stubGlobal("fetch", fetchMock);
    await expect(createGenerationTaskPreviewUrl("task-30")).resolves.toBe(
      "https://cdn.example/strict-30.mp4",
    );
    expect(
      fetchMock.mock.calls.map(([url, init]) => [
        String(url),
        init?.method ?? "GET",
      ]),
    ).toEqual([
      [expect.stringContaining("/generation-tasks/task-30/preview-url"), "GET"],
      [expect.stringContaining("/generation-tasks/task-30/archive"), "POST"],
      [expect.stringContaining("/assets/strict-asset/download-url"), "POST"],
    ]);
  });

  it.each([401, 409, 503])(
    "校验失败%s时不返回原片或触发生成",
    async (status) => {
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(preparationRequired())
        .mockResolvedValueOnce(
          Response.json(
            {
              detail: {
                code: "RESULT_ARCHIVE_UNAVAILABLE",
                message: "保存失败",
              },
            },
            { status },
          ),
        );
      vi.stubGlobal("fetch", fetchMock);
      await expect(createGenerationTaskPreviewUrl("task-30")).rejects.toThrow();
      expect(fetchMock).toHaveBeenCalledTimes(2);
    },
  );

  it("短档直链沿用现有播放流程", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({ url: "https://cdn.example/short.mp4" }),
      );
    vi.stubGlobal("fetch", fetchMock);
    await expect(createGenerationTaskPreviewUrl("task-15")).resolves.toBe(
      "https://cdn.example/short.mp4",
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("API base URL resolution", () => {
  it("uses the serving HTTPS origin for a production web build", () => {
    expect(
      resolveApiBaseUrl(undefined, true, {
        origin: "https://video.example.com",
        protocol: "https:",
      }),
    ).toBe("https://video.example.com");
  });

  it("throws an error when no API base URL is configured (CW-015: remove loopback fallback)", () => {
    // CW-015: 正式客户构建必须有唯一地址来源，缺地址时 fail-closed
    expect(() =>
      resolveApiBaseUrl(undefined, true, {
        origin: "tauri://localhost",
        protocol: "tauri:",
      }),
    ).toThrow("API base URL is required");
    expect(() =>
      resolveApiBaseUrl(undefined, false, {
        origin: "http://127.0.0.1:5173",
        protocol: "http:",
      }),
    ).toThrow("API base URL is required");
  });

  it("fails closed at runtime when VITE_API_BASE_URL is missing (CW-015 n1: integration path)", async () => {
    // n1: 覆盖“运行时 env 缺失 → 真实 API 调用抛错”的端到端 fail-closed 路径。
    // 上面的用例直接调用 resolveApiBaseUrl；这里经 getHealth() → requestJson()
    // → apiBaseUrl() 的真实调用链验证：客户构建缺唯一地址来源时，业务请求在发出
    // 前就抛错，而不是静默回退到 loopback origin。全局 beforeEach 已 stub 地址，
    // 这里临时置空以进入缺地址路径。
    vi.stubEnv("VITE_API_BASE_URL", "");
    await expect(getHealth()).rejects.toThrow("API base URL is required");
  });

  it("prefers and normalizes an explicitly configured API origin", () => {
    expect(
      resolveApiBaseUrl(" https://api.example.com/ ", true, {
        origin: "https://video.example.com",
        protocol: "https:",
      }),
    ).toBe("https://api.example.com");
  });
});

describe("customer-visible service errors", () => {
  it.each([
    [
      "RESULT_ARCHIVE_IN_PROGRESS",
      "成片正在保存，请稍后刷新任务核对；不会重新生成或扣费。",
    ],
    [
      "RESULT_ARCHIVE_LEASE_LOST",
      "本次保存已中断，请刷新任务核对后再试；不会重新生成或扣费。",
    ],
  ])(
    "archive conflict %s explains the safe next step",
    async (code, message) => {
      const fetchMock = vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            detail: { code, message: "backend archive conflict" },
          }),
          {
            status: 409,
            headers: { "Content-Type": "application/json" },
          },
        ),
      );
      vi.stubGlobal("fetch", fetchMock);
      await expect(
        archiveGenerationTask("archive-test-task"),
      ).rejects.toMatchObject({
        message,
        code,
        status: 409,
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );

  it("cloud frame validation explains how to repair the input", () => {
    expect(
      customerVisibleErrorMessage({
        code: "H3_REQUIRES_CLOUD_STORAGE",
        message: "METASO H3 requires an HTTPS first-frame URL",
      }),
    ).toBe(
      "所选素材尚未存入当前云端素材库。请选择已归档的素材，或联系管理员完成云端存储配置后重新上传。",
    );
  });
  it("preserves actionable analysis storage guidance before generic provider branding", () => {
    expect(
      customerVisibleErrorMessage({
        code: "ANALYSIS_VIDEO_URL_UNAVAILABLE",
        message: "请在设置中切换至腾讯云 COS 后重新上传。",
      }),
    ).toBe(
      "当前视频尚未就绪，无法交给云端分析。请联系管理员配置云端素材存储，再重新上传视频。",
    );
  });
  it.each([
    [
      { code: "METASO_UPSTREAM_TIMEOUT", message: "MiniMax H3 timeout" },
      "视频生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "APILIO_REQUEST_FAILED", message: "Gemini unavailable" },
      "视频拆解服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      {
        code: "APILIO_SETTINGS_UNAVAILABLE",
        message: "生成人物置换首帧失败：Apilio key missing",
      },
      "首帧生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "IMAGE_FAILED", message: "GPT Image returned no output" },
      "首帧生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "COS_UPLOAD_FAILED", message: "腾讯云 COS denied" },
      "素材库暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "SCRIPT_FAILED", message: "DeepSeek timeout" },
      "文案优化服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "ZPAY_UNAVAILABLE", message: "gateway rejected" },
      "在线支付暂时不可用，请稍后重试；如已扣款，请勿重复支付并联系客服。",
    ],
    // 上线前检查 P2-4：补齐缺口的四个供应商 pattern（纵深防御——服务端
    // 文案当前全中性，此处保证未来任何一处带供应商名的报错也被拦下）。
    [
      { code: "ORAL_TASK_FAILED", message: "hifly render error" },
      "数字人口播服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "VIRAL_FETCH_FAILED", message: "TikHub upstream timeout" },
      "爆款数据服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "ASR_FAILED", message: "DashScope quota exceeded" },
      "音频转写服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
    [
      { code: "LINK_RESOLUTION_FAILED", message: "douyidou解析超时" },
      "链接解析服务暂时不可用，请稍后重试；如持续失败，请联系客服。",
    ],
  ])("maps a branded provider failure to neutral copy", (error, expected) => {
    expect(customerVisibleErrorMessage(error)).toBe(expected);
  });

  // 参考生视频的提示词结构门禁（422 H3_STRUCTURE_INVALID）是用户可自救的业务校验：
  // 错误码里的 `H3_` 只是内部命名，不能被当成供应商名而把重写指引换成「服务不可用」。
  it.each([
    "提示词缺少当前模式的必要段落。请用「生成标准提示词」重写，或按六段式结构手动修改。",
    "提示词段落顺序不正确。请用「生成标准提示词」重写，或按六段式结构手动修改。",
    "请使用完整提示词正文和 [Shot 1] 镜头标记，不要带代码围栏。",
  ])(
    "keeps the prompt-structure guidance instead of branding it: %s",
    (message) => {
      expect(
        customerVisibleErrorMessage({
          code: "H3_STRUCTURE_INVALID",
          message,
          requestId: "request-structure-1",
        }),
      ).toBe(message);
    },
  );

  it("still brands provider failures that share the H3_ code prefix", () => {
    expect(
      customerVisibleErrorMessage({
        code: "H3_PROVIDER_FAILED",
        message: "upstream failed",
        requestId: "request-provider-1",
      }),
    ).toBe(
      "视频生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。 问题编号：request-provider-1",
    );
  });

  it("still brands a structure error whose message itself leaks the provider token", () => {
    expect(
      customerVisibleErrorMessage({
        code: "H3_STRUCTURE_INVALID",
        message: "请使用完整 H3 正文和镜头标记。",
      }),
    ).toBe("视频生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。");
  });

  it("keeps actionable non-branded errors and adds request ids only after mapping", () => {
    expect(
      customerVisibleErrorMessage({
        code: "METASO_FAILED",
        message: "upstream failed",
        requestId: "request-123",
      }),
    ).toBe(
      "视频生成服务暂时不可用，请稍后重试；如持续失败，请联系客服。 问题编号：request-123",
    );
    expect(customerVisibleErrorMessage("参考视频时长必须为 4–15 秒")).toBe(
      "参考视频时长必须为 4–15 秒",
    );
  });

  it("turns transport failures into the caller's customer-safe fallback", () => {
    expect(
      customerVisibleErrorMessage(
        new TypeError("Failed to fetch"),
        "项目列表暂不可用，请检查网络连接后重试。",
      ),
    ).toBe("项目列表暂不可用，请检查网络连接后重试。");
  });

  it.each([
    [
      "ACTIVATION_UNAVAILABLE",
      "该激活码当前无法使用，请确认激活码仍在有效期内。",
    ],
    [
      "PAIRING_UNAVAILABLE",
      "该激活码当前无法用于设备配对，请联系服务人员处理。",
    ],
    [
      "SUB_ACCOUNT_QUOTA_EXCEEDED",
      "本月额度已用完，请联系母账号调整额度后重试。",
    ],
  ])("localizes customer account error %s", (code, expected) => {
    expect(
      customerVisibleErrorMessage({
        code,
        message: "The activation code cannot be used.",
      }),
    ).toBe(expected);
  });
});

describe("customer workspace session lifecycle", () => {
  const customerSessionText = "customer-session-fixture";

  afterEach(() => {
    setCustomerSessionToken(null);
    vi.unstubAllGlobals();
  });

  it.each([
    ["SESSION_REPLACED", CUSTOMER_SESSION_REPLACED_EVENT],
    ["DEVICE_REVOKED", CUSTOMER_SESSION_REVOKED_EVENT],
  ])(
    "dispatches the exact %s lifecycle event for shared workspace requests",
    async (code, eventName) => {
      const detail = { code, message: "session unavailable" };
      const response = () => ({
        ok: false,
        status: 401,
        headers: new Headers({ "X-Request-Id": "request-lifecycle-1" }),
        json: vi.fn().mockResolvedValue({ detail }),
      });
      const fetchResponse = {
        ...response(),
        clone: vi.fn(() => response()),
      };
      const listener = vi.fn();
      window.addEventListener(eventName, listener, { once: true });
      setCustomerSessionToken(customerSessionText);
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(fetchResponse));

      await expect(listProjects()).rejects.toThrow();

      expect(listener).toHaveBeenCalledTimes(1);
      window.removeEventListener(eventName, listener);
    },
  );

  it("ignores an older workspace 401 whose body finishes after a new session attaches", async () => {
    let resolveErrorBody:
      | ((value: { detail: { code: string; message: string } }) => void)
      | undefined;
    const delayedErrorBody = new Promise<{
      detail: { code: string; message: string };
    }>((resolve) => {
      resolveErrorBody = resolve;
    });
    const cloneJson = vi.fn(() => delayedErrorBody);
    const fetchResponse = {
      ok: false,
      status: 401,
      headers: new Headers({ "X-Request-Id": "request-delayed-401" }),
      json: vi.fn().mockResolvedValue({
        detail: { code: "SESSION_EXPIRED", message: "older session expired" },
      }),
      clone: vi.fn(() => ({
        ok: false,
        status: 401,
        headers: new Headers({ "X-Request-Id": "request-delayed-401" }),
        json: cloneJson,
      })),
    };
    const listener = vi.fn();
    window.addEventListener(CUSTOMER_SESSION_EXPIRED_EVENT, listener);
    const releaseOlder = attachCustomerSessionToken("older-session");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(fetchResponse));

    const pendingRequest = listProjects();
    await vi.waitFor(() => expect(cloneJson).toHaveBeenCalledTimes(1));
    const releaseCurrent = attachCustomerSessionToken("current-session");
    resolveErrorBody?.({
      detail: { code: "SESSION_EXPIRED", message: "older session expired" },
    });

    await expect(pendingRequest).rejects.toThrow();
    expect(listener).not.toHaveBeenCalled();

    releaseOlder();
    releaseCurrent();
    window.removeEventListener(CUSTOMER_SESSION_EXPIRED_EVENT, listener);
  });

  it("does not expire a newly attached session for a request sent during the credential handoff", async () => {
    let finishRequest: ((response: Response) => void) | undefined;
    const response = new Promise<Response>((resolve) => {
      finishRequest = resolve;
    });
    const fetchMock = vi.fn((_url: string, _init?: RequestInit) => response);
    vi.stubGlobal("fetch", fetchMock);
    setCustomerSessionToken(null);
    setInternalAccessToken(null);
    const listener = vi.fn();
    window.addEventListener(CUSTOMER_SESSION_EXPIRED_EVENT, listener);
    const pendingRequest = listProjects();
    const failure = expect(pendingRequest).rejects.toThrow();
    expect(
      new Headers(fetchMock.mock.calls[0]?.[1]?.headers).has("Authorization"),
    ).toBe(false);
    const releaseCurrent = attachCustomerSessionToken(customerSessionText);
    try {
      finishRequest?.(
        new Response(
          JSON.stringify({
            detail: { code: "SESSION_EXPIRED", message: "missing session" },
          }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      );
      await failure;
      expect(listener).not.toHaveBeenCalled();
    } finally {
      releaseCurrent();
      window.removeEventListener(CUSTOMER_SESSION_EXPIRED_EVENT, listener);
    }
  });
});

const generationVersion = {
  id: "version-1",
  project_id: "project-1",
  asset_id: null,
  kind: "script",
  version_number: 1,
  payload: {},
  created_by_user_id: "employee_1",
  created_at: "2030-01-01T00:00:00Z",
};

describe("generation workflow API", () => {
  afterEach(() => {
    setCustomerSessionToken(null);
    setInternalAccessToken(null);
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("工作台基准：连续读取批次列表和详情、重试任务、取消排队批次", async () => {
    const token = `web-session:${crypto.randomUUID()}`;
    setCustomerSessionToken(token);
    const batch = { id: "batch/1 ?", status: "QUEUED" };
    const page = { items: [batch], total: 2, next_cursor: "next/+" };
    const task = { id: "task/1 ?", status: "PENDING" };
    const detail = { ...batch, tasks: [task] };
    const retry = { idempotency_key: "retry-key", retry_reason: "重新归档" };
    const fetchMock = vi.fn(async (url: string, _init: RequestInit) => {
      if (url.includes("?")) return Response.json(page);
      if (url.endsWith("/retry")) return Response.json(task);
      if (url.endsWith("/cancel"))
        return Response.json({ id: "batch/2", status: "CANCELLED" });
      return Response.json(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    let result: unknown;
    await measureStudio(
      "generation-api",
      async () => {
        const start = fetchMock.mock.calls.length;
        result = [
          await listGenerationBatches({
            projectId: "project/1",
            createdByUserId: "user 1",
            status: "QUEUED",
            needsAttention: false,
            limit: 10,
            cursor: "a+/=",
          }),
          await getGenerationBatch(batch.id),
          await retryGenerationTask(task.id, retry),
          await cancelGenerationBatch("batch/2"),
        ];
        expect(fetchMock.mock.calls.length - start).toBe(4);
      },
      () => ({ requests: fetchMock.mock.calls.length }),
    );
    expect(result).toEqual([page, detail, task, undefined]);
    const base = "http://127.0.0.1:8000/api";
    const calls = fetchMock.mock.calls.slice(-4);
    expect(
      calls.map(([url, init]) => [
        url,
        init.method ?? "GET",
        init.body && JSON.parse(String(init.body)),
      ]),
    ).toEqual([
      [
        `${base}/generation-batches?project_id=project%2F1&created_by_user_id=user+1&status=QUEUED&needs_attention=false&limit=10&cursor=a%2B%2F%3D`,
        "GET",
        undefined,
      ],
      [`${base}/generation-batches/batch%2F1%20%3F`, "GET", undefined],
      [`${base}/generation-tasks/task%2F1%20%3F/retry`, "POST", retry],
      [`${base}/generation-batches/batch%2F2/cancel`, "POST", undefined],
    ]);
    for (const [, init] of calls) {
      const headers = new Headers(init.headers);
      expect(headers.get("Authorization")).toBe(`Bearer ${token}`);
      expect(headers.get("X-Customer-Web")).toBe("1");
      expect(headers.has("X-Dev-User-Id")).toBe(false);
      expect(headers.get("Content-Type")).toBe(
        init.body ? "application/json" : null,
      );
    }
  });

  it("重试冲突和取消越权保留服务端错误码，每次操作只发送一次请求", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json(
          { detail: { code: "TASK_SUPERSEDED" } },
          { status: 409, headers: { "X-Request-Id": "req-1" } },
        ),
      )
      .mockResolvedValueOnce(
        Response.json(
          {
            detail: {
              code: "BATCH_CANCEL_FORBIDDEN",
              message: "只能取消自己提交的任务。",
            },
          },
          { status: 403 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      retryGenerationTask("task", {
        idempotency_key: "retry-key",
        retry_reason: "重新归档",
      }),
    ).rejects.toMatchObject({
      status: 409,
      code: "TASK_SUPERSEDED",
      message:
        "上游内容已变化，请重新确认后再试（错误代码：TASK_SUPERSEDED）；问题编号：req-1",
    });
    await expect(cancelGenerationBatch("batch")).rejects.toMatchObject({
      status: 403,
      code: "BATCH_CANCEL_FORBIDDEN",
      message: "取消任务失败：只能取消自己提交的任务。（403）",
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("archives an existing direct result and starts an HTTP download without reading MP4 bytes", async () => {
    setCustomerSessionToken("test-customer-session");
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ result_asset_id: "asset 1" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ url: "https://signed.example/result.mp4" }),
      });
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        expect(this.href).toBe("https://signed.example/result.mp4");
        expect(this.download).toBe("direct-task.mp4");
      });
    vi.stubGlobal("fetch", fetchMock);
    const result = await downloadGenerationTaskResult(
      "task 1",
      "direct-task.mp4",
    );
    expect(result).toEqual({ status: "started" });
    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "http://127.0.0.1:8000/api/generation-tasks/task%201/archive",
      "http://127.0.0.1:8000/api/assets/asset%201/download-url",
    ]);
    for (const call of fetchMock.mock.calls) {
      expect(call[1].method).toBe("POST");
      expect(new Headers(call[1].headers).get("Authorization")).toBe(
        "Bearer test-customer-session",
      );
    }
    expect(click).toHaveBeenCalledOnce();
  });

  it.each([403, 404, 409, 503])(
    "does not download or resubmit generation when archive returns %i",
    async (status) => {
      const fetchMock = vi.fn().mockResolvedValue({
        ok: false,
        status,
        json: async () => ({ detail: { code: "RESULT_NOT_AVAILABLE" } }),
      });
      const click = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => undefined);
      vi.stubGlobal("fetch", fetchMock);
      await expect(
        downloadGenerationTaskResult("task-other", "video.mp4"),
      ).rejects.toThrow();
      expect(fetchMock).toHaveBeenCalledOnce();
      expect(click).not.toHaveBeenCalled();
    },
  );

  it("does not claim download started before archive provides an asset", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ result_asset_id: null }),
    });
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      downloadGenerationTaskResult("task-pending", "video.mp4"),
    ).rejects.toThrow("成片尚未保存完成");
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("starts a signed result download without a second fetch or an in-memory blob", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ url: "https://signed.example/result.mp4" }),
    });
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        expect(this.href).toBe("https://signed.example/result.mp4");
        expect(this.download).toBe("task-1.mp4");
      });
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      downloadGenerationResult("asset 1", "task-1.mp4"),
    ).resolves.toEqual({ status: "started" });
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://127.0.0.1:8000/api/assets/asset%201/download-url",
    );
    expect(click).toHaveBeenCalledOnce();
  });

  it("rejects a missing download URL instead of navigating to the current page", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ url: "" }) }),
    );
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    await expect(
      downloadGenerationResult("asset 1", "video.mp4"),
    ).rejects.toThrow("下载链接");
    expect(click).not.toHaveBeenCalled();
  });

  it("uses the local character cache for previews and manual downloads", async () => {
    vi.useFakeTimers();
    const characterBlob = new Blob(["character"], { type: "image/png" });
    const cachedUrl =
      "http://127.0.0.1:8000/api/assets/character-cache/cache.png?expires=1&sig=test";
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ url: cachedUrl }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ url: cachedUrl }),
      })
      .mockResolvedValueOnce({
        ok: true,
        blob: async () => characterBlob,
      });
    const createObjectUrl = vi.fn(() => "blob:character");
    const revokeObjectUrl = vi.fn();
    const anchorClick = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("URL", {
      createObjectURL: createObjectUrl,
      revokeObjectURL: revokeObjectUrl,
    });

    await expect(getCachedCharacterAssetUrl("asset 1")).resolves.toEqual({
      url: cachedUrl,
    });
    await downloadCharacterAsset("asset 1", "人物.png");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "http://127.0.0.1:8000/api/assets/asset%201/cached-url",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "http://127.0.0.1:8000/api/assets/asset%201/cached-url",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      cachedUrl,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(createObjectUrl).toHaveBeenCalledWith(characterBlob);
    expect(anchorClick).toHaveBeenCalledOnce();

    await vi.advanceTimersByTimeAsync(1_000);
    expect(revokeObjectUrl).toHaveBeenCalledWith("blob:character");
  });

  it("returns the signed streaming url directly for in-player preview", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce({
      ok: true,
      json: async () => ({ url: "https://signed.example/preview.mp4" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(createGenerationResultPreviewUrl("asset 1")).resolves.toBe(
      "https://signed.example/preview.mp4",
    );

    // 预签名 URL 直连 video src：只签发地址，不再二次拉取 blob。
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/assets/asset%201/download-url",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("rejects a preview response without a signed url", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce({
      ok: true,
      json: async () => ({}),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(createGenerationResultPreviewUrl("asset 1")).rejects.toThrow(
      "预览链接获取失败，请重试。",
    );
  });

  it("covers script, prompt, runtime, batch, retry and result download routes", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => generationVersion })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          version: generationVersion,
          stale: false,
          stale_reasons: [],
        }),
      })
      .mockResolvedValueOnce({ ok: true, json: async () => generationVersion })
      .mockResolvedValueOnce({ ok: true, json: async () => generationVersion })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          version: generationVersion,
          stale: false,
          stale_reasons: [],
        }),
      })
      .mockResolvedValueOnce({ ok: true, json: async () => generationVersion })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          min_quantity: 1,
          max_quantity: 4,
          estimated_cost_per_task: null,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          id: "batch-1",
          project_id: "project-1",
          prompt_version_id: "prompt-1",
          status: "QUEUED",
          quantity: 2,
          stale: false,
          progress: {
            total_count: 2,
            terminal_count: 0,
            progress_percent: 0,
            counts: {},
          },
          tasks: [],
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ status: "accepted" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ url: "https://download.example/result.mp4" }),
      });
    vi.stubGlobal("fetch", fetchMock);

    await createScriptVersion("project 1", {
      source: "custom",
      text: "口播稿",
      shot_card_version_id: "shot-1",
    });
    await getLatestScriptVersion("project 1");
    await compileGenerationPrompt("project 1", {
      script_version_id: "script-1",
      shot_card_version_id: "shot-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 10,
      resolution: "768P",
      ratio: "adaptive",
    });
    await reviseGenerationPrompt("project 1", {
      base_prompt_version_id: "prompt-1",
      prompt_text: "修订 Prompt",
    });
    await getLatestGenerationPrompt("project 1");
    await lockGenerationPrompt("project 1", "prompt 1");
    await getGenerationRuntimeLimits();
    await createGenerationBatch("project 1", {
      quantity: 2,
      prompt_version_id: "prompt-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 10,
      resolution: "768P",
      ratio: "adaptive",
      idempotency_key: "key-1",
      provider: "fake_h3",
      fake_audio_quality: "ok",
    });
    await retryGenerationTask("task 1", {
      idempotency_key: "retry-key-1",
      retry_reason: "重新归档",
    });
    await getGenerationResultDownloadUrl("asset 1");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "http://127.0.0.1:8000/api/projects/project%201/scripts",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          source: "custom",
          text: "口播稿",
          shot_card_version_id: "shot-1",
        }),
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "http://127.0.0.1:8000/api/projects/project%201/prompts/revise",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      6,
      "http://127.0.0.1:8000/api/projects/project%201/prompts/prompt%201/lock",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      8,
      "http://127.0.0.1:8000/api/projects/project%201/generation-batches",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      9,
      "http://127.0.0.1:8000/api/generation-tasks/task%201/retry",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          idempotency_key: "retry-key-1",
          retry_reason: "重新归档",
        }),
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      10,
      "http://127.0.0.1:8000/api/assets/asset%201/download-url",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("posts wallet-backed regeneration contracts for batches and tasks", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "replacement-batch" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const input = {
      idempotency_key: "paid-regeneration-key",
      estimated_cost_snapshot: 2.5,
      generation_reason: "人工确认重新生成",
    };

    await regenerateGenerationBatch("batch 1", input);
    await regenerateGenerationTask("task 1", input);

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "http://127.0.0.1:8000/api/generation-batches/batch%201/regenerate",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify(input),
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "http://127.0.0.1:8000/api/generation-tasks/task%201/regenerate",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify(input),
      }),
    );
  });

  it.each([
    [401, "登录已失效，请重新进入工作台"],
    [403, "当前账号无权执行此操作"],
    [409, "上游内容已变化，请重新确认后再试"],
    [
      422,
      "保存口播稿失败：参数校验未通过，请核对文案、首帧、时长和画幅（HTTP 422）",
    ],
    [429, "请求过于频繁，请稍后重试"],
    [500, "生成服务暂不可用，请稍后重试"],
  ])("maps generation HTTP %s to a Chinese error", async (status, message) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status,
        json: async () => ({}),
      }),
    );

    await expect(
      createScriptVersion("project-1", {
        source: "custom",
        text: "口播稿",
        shot_card_version_id: "shot-1",
      }),
    ).rejects.toThrow(message);
  });

  it("配额超限的 403 保留业务代码，可翻译为额度提示而非泛化的无权操作", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 403,
        json: async () => ({
          detail: {
            code: "SUB_ACCOUNT_QUOTA_EXCEEDED",
            message:
              "本月额度已用完（已用 8 / 限额 10 积分），请联系母账号调整额度。",
          },
        }),
      }),
    );
    const error = await createScriptVersion("project-1", {
      source: "custom",
      text: "口播稿",
      shot_card_version_id: "shot-1",
    }).catch((cause: Error) => cause);
    expect(error).toBeInstanceOf(Error);
    expect((error as { code?: string }).code).toBe(
      "SUB_ACCOUNT_QUOTA_EXCEEDED",
    );
    expect(customerVisibleErrorMessage(error)).toBe(
      "本月额度已用完，请联系母账号调整额度后重试。",
    );
  });

  it("参考时长拒绝保留可执行的修复提示", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 422,
        json: async () => ({
          detail: {
            code: "INDEPENDENT_REFERENCE_DURATION_INVALID",
            message: "internal detail",
          },
        }),
      }),
    );
    await expect(
      createScriptVersion("project-1", {
        source: "custom",
        text: "口播稿",
        shot_card_version_id: "shot-1",
      }),
    ).rejects.toThrow(
      "参考视频/音频每段须为2–15秒；缺少时长的历史素材请重新上传后选取。",
    );
  });

  it("参数校验错误指出具体字段和约束，不泄露提交内容", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 422,
        headers: new Headers({ "X-Request-Id": "request-invalid-input" }),
        json: async () => ({
          detail: [
            {
              loc: ["body", "opening_action"],
              type: "string_too_long",
              ctx: { max_length: 1000 },
              input: "private script",
            },
            {
              loc: ["body", "ratio"],
              type: "literal_error",
              input: "private value",
            },
          ],
        }),
      }),
    );
    const error = await createScriptVersion("project-1", {
      source: "custom",
      text: "口播稿",
      shot_card_version_id: "shot-1",
    }).catch((cause: Error) => cause);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toContain("开场衔接：最多 1000 个字符");
    expect((error as Error).message).toContain("画幅：请选择支持的选项");
    expect((error as Error).message).toContain("request-invalid-input");
    expect((error as Error).message).not.toContain("private");
  });

  it("保留业务参数拒绝的具体原因及错误编号", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 422,
        json: async () => ({
          detail: {
            code: "SCRIPT_TEXT_REQUIRED",
            message: "口播文案不能为空，请填写后重新确认。",
          },
        }),
      }),
    );
    await expect(
      createScriptVersion("project-1", {
        source: "custom",
        text: "",
        shot_card_version_id: "shot-1",
      }),
    ).rejects.toThrow("口播文案不能为空，请填写后重新确认。");
  });

  it("maps generation timeout and offline failures to Chinese errors", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("aborted", "AbortError"))
      .mockRejectedValueOnce(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", fetchMock);
    const input = {
      source: "custom" as const,
      text: "口播稿",
      shot_card_version_id: "shot-1",
    };

    await expect(createScriptVersion("project-1", input)).rejects.toThrow(
      "保存口播稿失败：请求超时，请重试",
    );
    const offlineError = await createScriptVersion("project-1", input).catch(
      (caught: unknown) => caught,
    );
    // CW-018: symmetric guard with the analysis-side test — lock the corrected
    // cloud wording AND assert the misleading local-service prompt is gone.
    expect((offlineError as Error).message).toBe(
      "保存口播稿失败：网络连接失败，请检查网络后重试",
    );
    expect((offlineError as Error).message).not.toMatch(/本地服务/);
  });

  it("preserves the server error code on generation failures", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => ({
          detail: {
            code: "PROMPT_STALE",
            message: "Upstream inputs changed.",
          },
        }),
      }),
    );

    const error = await createGenerationBatch("project-1", {
      quantity: 1,
      prompt_version_id: "prompt-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 10,
      resolution: "768P",
      ratio: "adaptive",
      idempotency_key: "key-1",
      provider: "fake_h3",
      fake_audio_quality: "ok",
    }).catch((requestError: unknown) => requestError);

    expect(error).toMatchObject({
      status: 409,
      code: "PROMPT_STALE",
      // 送生成的 PROMPT_STALE 也改成可行动文案：不再丢出“上游内容已变化”。
      message:
        "上游（拆解、分镜、文案或首帧）已更新，最终提示词已失效：请重新合成后再继续。",
    });
  });

  // 合成最终提示词的 409 各自对应一个不同的自救动作（补开场衔接、勾压缩、改文案、
  // 重存分镜）。统一兜底成"上游内容已变化"会把服务端已经给出的可行动原因丢掉，
  // 用户既不知道哪一步出错，也找不到修正入口。
  it.each([
    ["FIRST_FRAME_ALIGNMENT_REQUIRED", /开场衔接/],
    ["TIMELINE_CONFIRMATION_REQUIRED", /压缩/],
    ["SCRIPT_TAG_INVALID", /纯文本/],
    ["DIALOGUE_MISMATCH", /台词/],
    ["SCRIPT_STALE", /文案/],
    ["SHOT_CARD_STALE", /分镜/],
    ["SCRIPT_SHOT_CARD_MISMATCH", /分镜/],
    ["FIRST_FRAME_CONFIRMATION_REQUIRED", /首帧/],
    ["SHOT_CARD_TIMELINE_INVALID", /拆解/],
    ["FIRST_FRAME_QUALITY_NOT_VERIFIED", /首帧/],
  ])(
    "explains compile conflict %s instead of the generic 409 copy",
    async (code, pattern) => {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue({
          ok: false,
          status: 409,
          json: async () => ({ detail: { code, message: "server detail" } }),
        }),
      );

      const error = await compileGenerationPrompt("project-1", {
        script_version_id: "script-1",
        shot_card_version_id: "shot-1",
        first_frame_asset_id: "frame-1",
        output_duration_seconds: 15,
        resolution: "768P",
        ratio: "adaptive",
      }).catch((requestError: unknown) => requestError);

      expect(error).toMatchObject({ status: 409, code });
      expect((error as Error).message).toMatch(pattern);
      expect((error as Error).message).not.toBe(
        "上游内容已变化，请重新确认后再试",
      );
    },
  );

  // 1 秒内但第一镜头更早结束的画面同样会被拦（服务端按第一镜头时间窗判断）。
  // 「首帧不是视频开头」对它不成立：客户明明选的是 1 秒内的画面，会以为系统出错。
  it("keeps the alignment copy true for a frame inside 1 second but past the first shot", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => ({
          detail: { code: "FIRST_FRAME_ALIGNMENT_REQUIRED", message: "x" },
        }),
      }),
    );

    const error = await compileGenerationPrompt("project-1", {
      script_version_id: "script-1",
      shot_card_version_id: "shot-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 15,
      resolution: "768P",
      ratio: "adaptive",
    }).catch((requestError: unknown) => requestError);

    expect((error as Error).message).toBe(
      "这张画面不能直接当作开场：请在「开场衔接」里写明如何从这张画面开始，或改选视频开头第一镜头里的画面，再合成。",
    );
  });

  // 服务端在 409 详情里带上 stale_reasons（到底是哪一环变旧）。只报“上游内容已变化”
  // 等于没说：用户不知道该回哪一步，这里必须把原因翻成环节名和下一步动作。
  // 动作对 stale_reasons 敏感：拆解更新→必须先重存分镜；提示词被取代→改用最新版。
  it.each([
    [
      "SCRIPT_STALE",
      ["SHOT_CARD_SUPERSEDED"],
      "分镜已更新，请重新保存文案后再合成。",
    ],
    [
      "SCRIPT_STALE",
      ["ANALYSIS_SUPERSEDED"],
      "视频拆解已更新，请重新保存分镜、再重新保存文案后合成。",
    ],
    [
      "SHOT_CARD_STALE",
      ["ANALYSIS_SUPERSEDED"],
      "视频拆解已更新，请重新保存分镜、再重新保存文案后合成。",
    ],
    [
      "PROMPT_STALE",
      ["PROMPT_SUPERSEDED"],
      "最终提示词已更新，请改用最新一版，或重新合成后再继续。",
    ],
  ])(
    "names the changed stage for %s with %j",
    async (code, staleReasons, expectedMessage) => {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue({
          ok: false,
          status: 409,
          json: async () => ({
            detail: {
              code,
              message: "server detail",
              stale_reasons: staleReasons,
            },
          }),
        }),
      );

      const error = await compileGenerationPrompt("project-1", {
        script_version_id: "script-1",
        shot_card_version_id: "shot-1",
        first_frame_asset_id: "frame-1",
        output_duration_seconds: 15,
        resolution: "768P",
        ratio: "adaptive",
      }).catch((requestError: unknown) => requestError);

      expect(error).toMatchObject({ status: 409, code, staleReasons });
      expect((error as Error).message).toBe(expectedMessage);
    },
  );

  it("names the changed stage when generation submission finds a stale prompt", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => ({
          detail: {
            code: "PROMPT_STALE",
            message: "Upstream inputs changed.",
            stale_reasons: ["SCRIPT_SUPERSEDED"],
          },
        }),
      }),
    );

    const error = await createGenerationBatch("project-1", {
      quantity: 1,
      prompt_version_id: "prompt-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 10,
      resolution: "768P",
      ratio: "adaptive",
      idempotency_key: "key-1",
      provider: "fake_h3",
      fake_audio_quality: "ok",
    }).catch((requestError: unknown) => requestError);

    expect(error).toMatchObject({ status: 409, code: "PROMPT_STALE" });
    expect((error as Error).message).toBe(
      "口播文案已更新，请重新合成最终提示词后再继续。",
    );
  });

  it("appends the error code when a 409 conflict is not yet mapped", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => ({
          detail: { code: "FUTURE_CONFLICT_CODE", message: "server detail" },
        }),
      }),
    );

    const error = await compileGenerationPrompt("project-1", {
      script_version_id: "script-1",
      shot_card_version_id: "shot-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 15,
      resolution: "768P",
      ratio: "adaptive",
    }).catch((requestError: unknown) => requestError);

    expect(error).toMatchObject({ status: 409, code: "FUTURE_CONFLICT_CODE" });
    expect((error as Error).message).toBe(
      "上游内容已变化，请重新确认后再试（错误代码：FUTURE_CONFLICT_CODE）",
    );
  });

  it("keeps the generic 409 copy when the server sends no known code", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 409,
        json: async () => ({}),
      }),
    );

    const error = await compileGenerationPrompt("project-1", {
      script_version_id: "script-1",
      shot_card_version_id: "shot-1",
      first_frame_asset_id: "frame-1",
      output_duration_seconds: 15,
      resolution: "768P",
      ratio: "adaptive",
    }).catch((requestError: unknown) => requestError);

    expect((error as Error).message).toBe("上游内容已变化，请重新确认后再试");
  });
});

describe("character reference and first-frame binding", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reads recommendations without creating a selection", async () => {
    const recommendation = { recommended_asset_ids_json: ["asset-1"] };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => recommendation,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      getCharacterReferenceRecommendation("project 1"),
    ).resolves.toEqual(recommendation);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects/project%201/character-reference-recommendation",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("sends explicit source features and selected character references", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "saved" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const features = {
      orientation: "FRONT" as const,
      shot_size: "HALF_BODY" as const,
      face_visible: true,
      body_completeness: "UPPER_BODY" as const,
    };

    await confirmSourceFrame("project-1", "source-1", features);
    await selectCharacterReferences("project-1", {
      selected_asset_ids: ["reference-1"],
      source_frame_selection_version_id: "source-selection-1",
      character_version_id: "character-version-1",
    });

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "http://127.0.0.1:8000/api/projects/project-1/source-frames/confirm",
      expect.objectContaining({
        body: JSON.stringify({
          source_frame_asset_id: "source-1",
          character_features: features,
        }),
        method: "POST",
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "http://127.0.0.1:8000/api/projects/project-1/character-reference-selection",
      expect.objectContaining({
        body: JSON.stringify({
          selected_asset_ids: ["reference-1"],
          source_frame_selection_version_id: "source-selection-1",
          character_version_id: "character-version-1",
        }),
        method: "POST",
      }),
    );
  });

  it("lets the server apply safe source-frame defaults during automatic confirmation", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "saved" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await confirmSourceFrame("project-1", "source-1");

    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects/project-1/source-frames/confirm",
      expect.objectContaining({
        body: JSON.stringify({ source_frame_asset_id: "source-1" }),
        method: "POST",
      }),
    );
  });

  it("仅接受首帧过期响应里的完整复用提示，并在确认时提交三个版本", async () => {
    const reuse = {
      analysis_version_id: "analysis-3",
      candidates_version_id: "candidates-2",
      shot_card_version_id: "shot-3",
    };
    const payload = {
      first_frame_candidates_version_id: "candidates-2",
      first_frame_asset_id: "frame-1",
      reuse,
    };
    const stale = (code: string, value: unknown) =>
      Response.json({ detail: { code, reuse: value } }, { status: 409 });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response("unavailable", { status: 409 }))
      .mockResolvedValueOnce(stale("OTHER", reuse))
      .mockResolvedValueOnce(
        stale("FIRST_FRAME_CANDIDATES_STALE", {
          ...reuse,
          shot_card_version_id: "",
        }),
      )
      .mockResolvedValueOnce(stale("FIRST_FRAME_CANDIDATES_STALE", reuse))
      .mockResolvedValueOnce(Response.json({ payload }));
    vi.stubGlobal("fetch", fetchMock);
    for (let i = 0; i < 3; i++) {
      await expect(getLatestProjectFirstFrames("p")).resolves.toEqual({
        version: null,
        stale: true,
      });
    }
    await expect(getLatestProjectFirstFrames("p")).resolves.toEqual({
      version: null,
      stale: true,
      reuse,
    });
    const result = await confirmFirstFrame("p", "frame-1", { reuse });
    expect(readFirstFrameSelectionPayload(result)).toEqual(payload);
    expect(fetchMock.mock.calls[4][0]).toMatch(/first-frames\/confirm$/);
    expect(JSON.parse(fetchMock.mock.calls[4][1].body)).toEqual({
      first_frame_asset_id: "frame-1",
      first_frame_candidates_version_id: "candidates-2",
      reuse_analysis_version_id: "analysis-3",
      reuse_shot_card_version_id: "shot-3",
    });
  });

  it("maps a stale latest generation and sends the frozen binding on regeneration", async () => {
    const generatedVersion = {
      id: "first-frame-candidates-1",
      project_id: "project-1",
      asset_id: "source-1",
      kind: "first_frame_candidates",
      version_number: 1,
      payload: { candidates: [] },
      created_by_user_id: "employee-1",
      created_at: "2030-01-01T00:00:00Z",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, status: 409 })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "first-frame-task-1" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          id: "first-frame-task-1",
          status: "SUCCEEDED",
          result_version_id: generatedVersion.id,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => generatedVersion,
      });
    vi.stubGlobal("fetch", fetchMock);

    await expect(getLatestProjectFirstFrames("project-1")).resolves.toEqual({
      version: null,
      stale: true,
    });
    await generateFirstFrames("project-1", {
      model: "nano-banana-pro-2k",
      prompt: "replace",
      quantity: 1,
      replace_scene: false,
      character_version_id: "character-version-1",
      character_reference_selection_id: "reference-selection-1",
      shot_card_version_id: "saved-opening-1",
    });

    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "http://127.0.0.1:8000/api/projects/project-1/first-frame-tasks",
      expect.objectContaining({
        method: "POST",
      }),
    );
    const submitted = JSON.parse(
      String(fetchMock.mock.calls[1]?.[1]?.body),
    ) as Record<string, unknown>;
    expect(submitted).toMatchObject({
      model: "nano-banana-pro-2k",
      prompt: "replace",
      quantity: 1,
      character_version_id: "character-version-1",
      character_reference_selection_id: "reference-selection-1",
      shot_card_version_id: "saved-opening-1",
    });
    expect(submitted.idempotency_key).toMatch(/^first-frame-/);
  });

  it("shares one character task poller across concurrent recovery callers", async () => {
    vi.useFakeTimers();
    const pending = { id: "character-task-shared", status: "RUNNING" };
    const succeeded = {
      id: "character-task-shared",
      status: "SUCCEEDED",
      result: { persona_id: "persona-1" },
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => pending })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const firstUpdates: string[] = [];
    const recoveredUpdates: string[] = [];
    const first = waitForCharacterSheetTask("character-task-shared", (task) =>
      firstUpdates.push(task.status),
    );
    await vi.advanceTimersByTimeAsync(0);
    const recovered = waitForCharacterSheetTask(
      "character-task-shared",
      (task) => recoveredUpdates.push(task.status),
    );
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(firstUpdates).toEqual(["RUNNING", "SUCCEEDED"]);
    expect(recoveredUpdates).toEqual(["RUNNING", "SUCCEEDED"]);
  });

  it("shares one first-frame task poller and broadcasts progress to recovery callers", async () => {
    vi.useFakeTimers();
    const pending = {
      id: "first-frame-task-shared",
      status: "PENDING",
      stage: "QUEUED",
    };
    const succeeded = {
      id: "first-frame-task-shared",
      status: "SUCCEEDED",
      stage: "SUCCEEDED",
      result_version_id: "version-shared",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => pending })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const firstUpdates: string[] = [];
    const recoveredUpdates: string[] = [];
    const first = waitForFirstFrameTask("first-frame-task-shared", (task) =>
      firstUpdates.push(task.stage),
    );
    const recovered = waitForFirstFrameTask("first-frame-task-shared", (task) =>
      recoveredUpdates.push(task.stage),
    );
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(firstUpdates).toEqual(["QUEUED", "SUCCEEDED"]);
    expect(recoveredUpdates).toEqual(["QUEUED", "SUCCEEDED"]);
  });
});

describe("project character version selection", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("loads only project-approved immutable character versions", async () => {
    const versions = [{ character_version_id: "character-version-3" }];
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => versions,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(listProjectCharacterVersions("project 1")).resolves.toEqual(
      versions,
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects/project%201/character-versions/available",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("selects by immutable character version id", async () => {
    const selection = {
      project_id: "project-1",
      character_version_id: "character-version-3",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => selection,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      chooseProjectMainCharacterVersion("project-1", "character-version-3"),
    ).resolves.toEqual(selection);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects/project-1/main-character",
      expect.objectContaining({
        body: JSON.stringify({ character_version_id: "character-version-3" }),
        headers: expect.any(Headers),
        method: "PUT",
        signal: expect.any(AbortSignal),
      }),
    );
  });
});

describe("getHealth", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("rejects a non-success response from the local API", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: false, status: 503 }),
    );

    await expect(getHealth()).rejects.toThrow("本地服务暂不可用（503）");
  });
});

describe("API error details", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows the server precheck message instead of only the HTTP status", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 422,
        json: async () => ({
          detail: {
            code: "VIDEO_DURATION_OUT_OF_RANGE",
            message: "检测到 16.20 秒，参考视频需为 4–15 秒。",
          },
        }),
      }),
    );

    await expect(completeVideoUpload("asset-1")).rejects.toThrow(
      "参考视频预检失败：检测到 16.20 秒，参考视频需为 4–15 秒。（422）",
    );
  });
});

describe("getGenerationBatch", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("loads a generation batch by id from the local API", async () => {
    const batch = {
      id: "batch 1",
      status: "RUNNING",
      quantity: 2,
      progress: {
        total_count: 2,
        terminal_count: 1,
        progress_percent: 50,
        counts: { succeeded: 1, running: 1, needs_attention: 0 },
      },
      tasks: [],
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => batch,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(getGenerationBatch("batch 1")).resolves.toEqual(batch);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/generation-batches/batch%201",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("rejects a non-success batch response from the local API", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: false, status: 404 }),
    );

    await expect(getGenerationBatch("missing")).rejects.toThrow(
      "任务批次暂不可用（404）",
    );
  });
});

describe("listGenerationBatches", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("loads a filtered cursor page without sending a request body", async () => {
    const page = {
      items: [],
      next_cursor: "next-cursor",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => page,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      listGenerationBatches({
        projectId: "project 1",
        createdByUserId: "admin 1",
        status: "NEEDS_ATTENTION",
        needsAttention: true,
        limit: 10,
        cursor: "cursor/value",
      }),
    ).resolves.toEqual(page);

    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/generation-batches?project_id=project+1&created_by_user_id=admin+1&status=NEEDS_ATTENTION&needs_attention=true&limit=10&cursor=cursor%2Fvalue",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect(request.method).toBeUndefined();
    expect(request.body).toBeUndefined();
  });
});

describe("createProject", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("按项目 ID 补读首屏外的项目，不创建副本", async () => {
    const project = { id: "project/old", reference_asset_id: "original" };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => project,
    });
    vi.stubGlobal("fetch", fetchMock);
    await expect(getProject(project.id)).resolves.toEqual(project);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0]?.[0]).toMatch(
      /\/api\/projects\/project%2Fold$/,
    );
    expect(fetchMock.mock.calls[0]?.[1]?.method ?? "GET").toBe("GET");
  });

  it("creates a project through the authenticated API without X-Dev-User-Id (CW-015)", async () => {
    const project = {
      id: "project-1",
      owner_user_id: "employee_1",
      name: "参考视频复刻",
      status: "ACTIVE",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => project,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(createProject("参考视频复刻")).resolves.toEqual(project);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ name: "参考视频复刻" }),
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    // CW-015: 正式客户构建不再使用开发身份路径
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });
});

describe("startVideoAnalysis", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("only enqueues analysis with the normal API timeout", async () => {
    const timeoutSpy = vi.spyOn(window, "setTimeout");
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: "analysis-1" }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await startVideoAnalysis("project-1", "asset-1");

    // MATERIAL-PERF-C：默认超时 5s→10s；本用例钉住分析入队走普通超时而非云操作超时。
    expect(timeoutSpy).toHaveBeenCalledWith(
      expect.any(Function),
      REQUEST_TIMEOUT_MS,
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/projects/project-1/analysis-tasks",
      expect.objectContaining({
        body: JSON.stringify({
          asset_id: "asset-1",
          reuse_existing: true,
        }),
      }),
    );
  });

  it("shares one analysis task poller across concurrent recovery callers", async () => {
    vi.useFakeTimers();
    const pending = { id: "analysis-task-shared", status: "RUNNING" };
    const succeeded = {
      id: "analysis-task-shared",
      status: "SUCCEEDED",
      result_version_id: "analysis-version-shared",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => pending })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const first = waitForAnalysisTask("analysis-task-shared");
    const recovered = waitForAnalysisTask("analysis-task-shared");
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("backs off polling instead of hammering a fixed 1.5s interval", async () => {
    vi.useFakeTimers();
    const running = { id: "analysis-task-backoff", status: "RUNNING" };
    const fetchMock = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => running });
    vi.stubGlobal("fetch", fetchMock);

    const pending = waitForAnalysisTask("analysis-task-backoff");
    // 先挂好终局断言：推进到死线时 rejection 必须已有 handler，否则会报 unhandled。
    const timeoutExpectation = expect(pending).rejects.toThrow("仍在后台");
    // 60 秒窗口：固定 1.5s 间隔会打约 40 次；指数退避后应骤降到 10 次上下。
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock.mock.calls.length).toBeLessThanOrEqual(12);

    // 推进到 20 分钟死线：总量仍应远低于固定间隔的约 800 次，并以可读错误收尾。
    await vi.advanceTimersByTimeAsync(20 * 60_000);
    await timeoutExpectation;
    expect(fetchMock.mock.calls.length).toBeLessThanOrEqual(80);
  });

  it("backs off script rewrite polling with the same policy", async () => {
    vi.useFakeTimers();
    const running = { id: "script-rewrite-backoff", status: "RUNNING" };
    const fetchMock = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => running });
    vi.stubGlobal("fetch", fetchMock);

    const pending = waitForScriptRewriteTask("script-rewrite-backoff");
    // 先挂好终局断言：推进到死线时 rejection 必须已有 handler，否则会报 unhandled。
    const timeoutExpectation = expect(pending).rejects.toThrow("仍在后台");
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock.mock.calls.length).toBeLessThanOrEqual(12);

    // 改写任务死线 10 分钟：走完仍应保持低频，并以可读错误收尾。
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    await timeoutExpectation;
    expect(fetchMock.mock.calls.length).toBeLessThanOrEqual(70);
  });

  it("returns a success from a backed-off poll within the early window", async () => {
    vi.useFakeTimers();
    const running = { id: "analysis-task-backoff-ok", status: "RUNNING" };
    const succeeded = {
      id: "analysis-task-backoff-ok",
      status: "SUCCEEDED",
      result_version_id: "av-backoff-ok",
    };
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      return { ok: true, json: async () => (calls < 6 ? running : succeeded) };
    });
    vi.stubGlobal("fetch", fetchMock);

    const result = waitForAnalysisTask("analysis-task-backoff-ok");
    await vi.advanceTimersByTimeAsync(30_000);

    await expect(result).resolves.toEqual(succeeded);
    // 前五次退避间隔累计约 20 秒，第 6 次查询即可在 30 秒窗口内看到终态。
    expect(calls).toBe(6);
  });

  it("reports analysis status without allowing a UI callback to stop polling", async () => {
    vi.useFakeTimers();
    const running = { id: "analysis-task-status", status: "RUNNING" };
    const succeeded = {
      id: "analysis-task-status",
      status: "SUCCEEDED",
      result_version_id: "analysis-version-status",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => running })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);
    const observer = vi.fn().mockImplementationOnce(() => {
      throw new Error("unmounted UI");
    });

    const result = waitForAnalysisTask("analysis-task-status", observer);
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(result).resolves.toEqual(succeeded);
    expect(observer).toHaveBeenNthCalledWith(1, running);
    expect(observer).toHaveBeenNthCalledWith(2, succeeded);
  });

  it("keeps the task and request numbers on a failed analysis poll (P1-4)", async () => {
    // 失败卡片要能直接展示「任务编号 + 问题编号」：轮询抛出的错误必须逐字段
    // 携带，而不是只剩一句 message。
    const failed = {
      id: "analysis-task-ref",
      status: "FAILED",
      error_code: "ANALYSIS_PROVIDER_FAILED",
      error_message: "视频拆解失败，请稍后重新拆解。",
      request_id: "req-support-42",
    };
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce({ ok: true, json: async () => failed })
        .mockResolvedValueOnce({
          ok: true,
          json: async () => ({ short_ref: "12AB34CD" }),
        }),
    );

    const failure = await waitForAnalysisTask("analysis-task-ref").catch(
      (cause: unknown) => cause,
    );

    expect(failure).toMatchObject({
      message: "视频拆解失败，请稍后重新拆解。 错误编号：12AB34CD",
      code: "ANALYSIS_PROVIDER_FAILED",
      taskId: "analysis-task-ref",
      requestId: "req-support-42",
    });
    expect(analysisFailureReference(failure)).toBe(
      "任务编号：analysis-task-ref；问题编号：req-support-42",
    );
  });

  it("shows only the numbers that exist for a legacy failed task (P1-4)", async () => {
    // 存量任务与未带请求头的调用没有 request_id：只展示任务编号，不拼空括号。
    const failed = {
      id: "analysis-task-legacy",
      status: "FAILED",
      error_code: null,
      error_message: "视频拆解失败，请稍后重新拆解。",
      request_id: null,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => failed }),
    );

    const failure = await waitForAnalysisTask("analysis-task-legacy").catch(
      (cause: unknown) => cause,
    );

    expect(failure).toMatchObject({ taskId: "analysis-task-legacy" });
    expect((failure as { requestId?: string }).requestId).toBeUndefined();
    expect(analysisFailureReference(failure)).toBe(
      "任务编号：analysis-task-legacy",
    );
    // 两个编号都缺失时返回空串，调用方据此决定不加括号。
    expect(analysisFailureReference(new Error("plain failure"))).toBe("");
  });

  it("enqueues source-frame extraction and shares its durable poller", async () => {
    vi.useFakeTimers();
    const queued = {
      id: "source-frame-task-shared",
      project_id: "project-1",
      asset_id: "asset-1",
      timestamps_seconds: [2.4, 6, 9.6],
      status: "PENDING",
    };
    const running = { ...queued, status: "RUNNING" };
    const succeeded = {
      ...queued,
      status: "SUCCEEDED",
      result_version_id: "source-frame-version-shared",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => queued })
      .mockResolvedValueOnce({ ok: true, json: async () => running })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const task = await extractSourceFrames(
      "project-1",
      "asset-1",
      queued.timestamps_seconds,
    );
    const first = waitForSourceFrameTask(task.id);
    const recovered = waitForSourceFrameTask(task.id);
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const enqueueBody = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(enqueueBody).toEqual(
      expect.objectContaining({
        asset_id: "asset-1",
        timestamps_seconds: [2.4, 6, 9.6],
        idempotency_key: expect.any(String),
      }),
    );
  });

  it("preserves the failed source-frame task for safe UI recovery", async () => {
    const failed = {
      id: "source-frame-task-failed",
      project_id: "project-1",
      asset_id: "asset-1",
      timestamps_seconds: [2.4],
      status: "FAILED",
      attempt: 1,
      result_version_id: null,
      error_code: "SOURCE_FRAME_TASK_RECOVERY_REQUIRED",
      error_message: "取帧任务执行中断，请重新开始。",
      retryable: true,
      created_at: "2026-09-02T00:00:00Z",
      updated_at: "2026-09-02T00:01:00Z",
      started_at: "2026-09-02T00:00:01Z",
      completed_at: "2026-09-02T00:01:00Z",
    } as const;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => failed }),
    );

    await expect(waitForSourceFrameTask(failed.id)).rejects.toMatchObject({
      name: "SourceFrameTaskFailedError",
      task: failed,
    });
  });

  it("cancels a source-frame task through its recovery endpoint", async () => {
    const cancelled = {
      id: "source-frame-task-cancelled",
      project_id: "project-1",
      asset_id: "asset-1",
      timestamps_seconds: [2.4],
      status: "FAILED",
      error_code: "SOURCE_FRAME_TASK_CANCELLED",
      retryable: true,
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => cancelled,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      cancelSourceFrameTask("source-frame-task-cancelled"),
    ).resolves.toEqual(cancelled);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/source-frame-tasks/source-frame-task-cancelled/cancel",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("enqueues script rewrite and shares its durable recovery poller", async () => {
    vi.useFakeTimers();
    const queued = {
      id: "script-rewrite-task-shared",
      project_id: "project-1",
      status: "PENDING",
      result: null,
    };
    const running = { ...queued, status: "RUNNING" };
    const succeeded = {
      ...queued,
      status: "SUCCEEDED",
      result: {
        rewritten_text: "新的二创稿。",
        provider: "deepseek",
        model: "deepseek-chat",
      },
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => queued })
      .mockResolvedValueOnce({ ok: true, json: async () => running })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const task = await rewriteProjectScript(
      "project-1",
      "待改写原稿。",
      "identity-1",
      "source-1",
      "rewrite-key-1",
    );
    const first = waitForScriptRewriteTask(task.id);
    const recovered = waitForScriptRewriteTask(task.id);
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const enqueueBody = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(enqueueBody).toEqual({
      text: "待改写原稿。",
      identity_id: "identity-1",
      source_asset_id: "source-1",
      idempotency_key: "rewrite-key-1",
    });
  });

  it("读取本次音频转写任务使用任务 ID 并编码路径", async () => {
    const task = { id: "asr/one", status: "RUNNING" };
    const fetchMock = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => task });
    vi.stubGlobal("fetch", fetchMock);
    await expect(getScriptFromAudioTask("asr/one")).resolves.toEqual(task);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://127.0.0.1:8000/api/script-from-audio-tasks/asr%2Fone",
    );
  });

  it("按人物或无人物作用域读取最新改写任务", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue({ ok: true, json: async () => null });
    vi.stubGlobal("fetch", fetchMock);

    await getLatestScriptRewriteTask("project-1", "identity 1", "source/1");
    await getLatestScriptRewriteTask("project-1");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "http://127.0.0.1:8000/api/projects/project-1/script-rewrite-tasks/latest?identity_scope=identity&identity_id=identity+1&source_asset_id=source%2F1",
      "http://127.0.0.1:8000/api/projects/project-1/script-rewrite-tasks/latest?identity_scope=none",
    ]);
  });

  it("enqueues H3 reconciliation and shares its durable recovery poller", async () => {
    vi.useFakeTimers();
    const queued = {
      id: "reconcile-operation-shared",
      task_id: "generation-task-1",
      status: "PENDING",
    };
    const running = { ...queued, status: "RUNNING" };
    const succeeded = { ...queued, status: "SUCCEEDED" };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, json: async () => queued })
      .mockResolvedValueOnce({ ok: true, json: async () => running })
      .mockResolvedValueOnce({ ok: true, json: async () => succeeded });
    vi.stubGlobal("fetch", fetchMock);

    const operation = await reconcileUncertainTask("generation-task-1", {
      idempotency_key: "reconcile-operation-key",
    });
    const first = waitForGenerationReconcileOperation(operation.id);
    const recovered = waitForGenerationReconcileOperation(operation.id);
    await vi.advanceTimersByTimeAsync(1_500);

    await expect(Promise.all([first, recovered])).resolves.toEqual([
      succeeded,
      succeeded,
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://127.0.0.1:8000/api/generation-tasks/generation-task-1/reconcile",
    );
  });

  it("tells a temporary network failure apart from an unusable model response", async () => {
    const unreachable = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      json: async () => ({
        detail: {
          code: "ANALYSIS_PROVIDER_UNREACHABLE",
          message: "无法连接视频拆解服务，请检查网络后重试。",
          failure_phase: "network",
          retryable: true,
        },
      }),
    });
    vi.stubGlobal("fetch", unreachable);

    await expect(startVideoAnalysis("project-1", "asset-1")).rejects.toThrow(
      /网络/,
    );

    const invalidResponse = vi.fn().mockResolvedValue({
      ok: false,
      status: 502,
      json: async () => ({
        detail: {
          code: "ANALYSIS_PROVIDER_FAILED",
          message: "视频拆解服务返回了无法解析的结果，请重试或更换参考视频。",
          failure_phase: "response",
          retryable: false,
        },
      }),
    });
    vi.stubGlobal("fetch", invalidResponse);

    await expect(startVideoAnalysis("project-1", "asset-1")).rejects.toThrow(
      /无法解析的结果/,
    );
  });

  it("explains a request rejected by server-side validation instead of showing a bare status", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 422,
      json: async () => ({
        detail: [
          {
            type: "less_than_equal",
            loc: ["body", "duration_seconds"],
            msg: "Input should be less than or equal to 15.1",
          },
        ],
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(startVideoAnalysis("project-1", "asset-1")).rejects.toThrow(
      /视频时长：格式不正确/,
    );
  });

  it("maps an analysis transport failure to a cloud hint, never a local-service prompt (CW-018)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    );

    const error = await startVideoAnalysis("project-1", "asset-1").catch(
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(Error);
    // CW-018: the customer product is cloud-only (CW-015 fail-closed base,
    // CW-021 removes the local backend), so a transport failure must guide the
    // customer to check their network — matching the server's own cloud wording
    // (“请检查网络后重试”) — and must never tell them to check a local service.
    expect((error as Error).message).toBe(
      "启动视频拆解失败：网络连接失败，请检查网络后重试",
    );
    expect((error as Error).message).not.toMatch(/本地服务/);
  });
});

describe("createVideoUploadIntent", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends a SHA-256 fingerprint so the server can skip duplicate uploads", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        asset_id: "asset-1",
        project_id: "project-1",
        storage_key: "projects/project-1/video.mp4",
        method: null,
        url: null,
        headers: {},
        expires_at: null,
        upload_required: false,
      }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["same-video"], "reference.mp4", {
      type: "video/mp4",
    });

    await createVideoUploadIntent("project-1", file);

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const body = JSON.parse(String(options.body));
    expect(body.sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(body.size_bytes).toBe(file.size);
  });
});

describe("getCurrentUser", () => {
  afterEach(() => {
    setCustomerSessionToken(null);
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("uses the customer session for shared workspace requests", async () => {
    vi.stubEnv("DEV", false);
    vi.stubEnv("PROD", true);
    const user = {
      id: "customer-1",
      username: "customer-1",
      display_name: "客户",
      role: "customer",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => user,
    });
    vi.stubGlobal("fetch", fetchMock);
    setCustomerSessionToken("customer-session-1");

    await expect(getCurrentUser()).resolves.toEqual(user);

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const headers = options.headers as Headers;
    expect(headers.get("Authorization")).toBe("Bearer customer-session-1");
    expect(headers.has("X-Dev-User-Id")).toBe(false);
  });

  it("does not let an older workspace cleanup clear the active session", async () => {
    const releaseOlder = attachCustomerSessionToken("older-session");
    const releaseCurrent = attachCustomerSessionToken("current-session");
    releaseOlder();
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        id: "customer-1",
        username: "customer-1",
        display_name: "Customer One",
        role: "customer",
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await getCurrentUser();

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(new Headers(options.headers).get("Authorization")).toBe(
      "Bearer current-session",
    );
    releaseCurrent();
  });

  it("loads the current user from auth/me without X-Dev-User-Id (CW-015)", async () => {
    const user = {
      id: "employee_1",
      username: "employee_1",
      display_name: "林夏",
      role: "employee",
    };
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => user,
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(getCurrentUser()).resolves.toEqual(user);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/auth/me",
      expect.objectContaining({
        headers: expect.any(Headers),
        signal: expect.any(AbortSignal),
      }),
    );
    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    // CW-015: 正式客户构建不再使用开发身份路径
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });

  it("does not fallback to a development identity in production builds", async () => {
    vi.stubEnv("DEV", false);
    vi.stubEnv("PROD", true);
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      json: async () => ({ detail: { message: "missing identity" } }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(getCurrentUser()).rejects.toThrow(
      "身份验证失败：missing identity（401）",
    );
    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });

  it("ignores an explicitly configured development identity in production builds", async () => {
    vi.stubEnv("DEV", false);
    vi.stubEnv("PROD", true);
    vi.stubEnv("VITE_DEV_USER_ID", "admin_1");
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      json: async () => ({ detail: { message: "missing identity" } }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(getCurrentUser()).rejects.toThrow(
      "身份验证失败：missing identity（401）",
    );
    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });
});

describe("admin API authentication", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("does not use X-Dev-User-Id for settings (CW-015: remove development identity path)", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ providers: {}, runtime: {} }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await getSettings();

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    // CW-015: 正式客户构建不再使用开发身份路径
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });

  it("does not use VITE_DEV_USER_ID for settings (CW-015: remove development identity path)", async () => {
    vi.stubEnv("VITE_DEV_USER_ID", "admin_1");
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ providers: {}, runtime: {} }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await getSettings();

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    // CW-015: 正式客户构建不再使用开发身份路径，即使设置了 VITE_DEV_USER_ID
    expect((options.headers as Headers).has("X-Dev-User-Id")).toBe(false);
  });
});

describe("uploadReferenceVideo", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it.each([
    ["http://127.0.0.1:5199", "/api/assets/local-objects/source.mp4"],
    [
      "https://studio.example.com/backend",
      "/api/studio/materials/uploads/a/content",
    ],
  ])(
    "resolves managed uploads through the configured API base %s",
    async (base, path) => {
      const headers = new Map<string, string>();
      const open = vi.fn();
      class ProxyUploadRequest {
        upload = { onprogress: null };
        status = 204;
        onload: (() => void) | null = null;
        open = open;
        setRequestHeader(name: string, value: string) {
          headers.set(name, value);
        }
        send() {
          this.onload?.();
        }
      }
      vi.stubEnv("VITE_API_BASE_URL", base);
      vi.stubGlobal("XMLHttpRequest", ProxyUploadRequest);
      setCustomerSessionToken("customer-proxy-upload-test");
      try {
        await uploadReferenceVideo(
          {
            asset_id: "a",
            project_id: "p",
            storage_key: "source.mp4",
            method: "PUT",
            url: path,
            headers: { "Content-Type": "video/mp4" },
            expires_at: "2030-01-01T00:00:00Z",
          },
          new File(["video"], "source.mp4", { type: "video/mp4" }),
          vi.fn(),
        );
        expect(open).toHaveBeenCalledWith("PUT", `${base}${path}`);
        expect(headers.get("Authorization")).toBe(
          "Bearer customer-proxy-upload-test",
        );
      } finally {
        setCustomerSessionToken(null);
      }
    },
  );

  it.each(["test-cloud-customer-token", "web-session:test-cloud-csrf"])(
    "does not send customer authentication headers to a cloud presigned URL (%s)",
    async (sessionToken) => {
      class CloudUploadRequest {
        static latest: CloudUploadRequest | null = null;
        headers = new Map<string, string>();
        onerror: (() => void) | null = null;
        onload: (() => void) | null = null;
        ontimeout: (() => void) | null = null;
        status = 200;
        timeout = 0;
        upload: { onprogress: ((event: ProgressEvent) => void) | null } = {
          onprogress: null,
        };

        constructor() {
          CloudUploadRequest.latest = this;
        }

        open() {}
        setRequestHeader(name: string, value: string) {
          this.headers.set(name, value);
        }
        send() {
          this.onload?.();
        }
      }

      vi.stubGlobal("XMLHttpRequest", CloudUploadRequest);
      setCustomerSessionToken(sessionToken);

      await uploadReferenceVideo(
        {
          asset_id: "asset-1",
          project_id: "project-1",
          storage_key: "projects/project-1/reference.mp4",
          method: "PUT",
          url: "https://cos.example.com/presigned-upload",
          headers: { "Content-Type": "video/mp4" },
          expires_at: "2030-01-01T00:00:00Z",
        },
        new File(["video"], "reference.mp4", { type: "video/mp4" }),
        vi.fn(),
      );

      expect(
        CloudUploadRequest.latest?.headers.get("X-Dev-User-Id"),
      ).toBeUndefined();
      setCustomerSessionToken(null);
      expect(CloudUploadRequest.latest?.headers.has("Authorization")).toBe(
        false,
      );
      expect(CloudUploadRequest.latest?.headers.has("X-Customer-Web")).toBe(
        false,
      );
      expect(CloudUploadRequest.latest?.headers.get("Content-Type")).toBe(
        "video/mp4",
      );
    },
  );

  it("does not send X-Dev-User-Id header for API uploads (CW-015: remove development identity path)", async () => {
    class LocalUploadRequest {
      static latest: LocalUploadRequest | null = null;
      headers = new Map<string, string>();
      onerror: (() => void) | null = null;
      onload: (() => void) | null = null;
      ontimeout: (() => void) | null = null;
      status = 204;
      timeout = 0;
      upload: { onprogress: ((event: ProgressEvent) => void) | null } = {
        onprogress: null,
      };

      constructor() {
        LocalUploadRequest.latest = this;
      }

      open() {}
      setRequestHeader(name: string, value: string) {
        this.headers.set(name, value);
      }
      send() {
        this.onload?.();
      }
    }

    vi.stubGlobal("XMLHttpRequest", LocalUploadRequest);

    await uploadReferenceVideo(
      {
        asset_id: "asset-1",
        project_id: "project-1",
        storage_key: "projects/project-1/reference.mp4",
        method: "PUT",
        url: "http://127.0.0.1:8000/api/assets/local-objects/projects/project-1/reference.mp4",
        headers: { "Content-Type": "video/mp4" },
        expires_at: "2030-01-01T00:00:00Z",
      },
      new File(["video"], "reference.mp4", { type: "video/mp4" }),
      vi.fn(),
    );

    // CW-015: 正式客户构建不再使用开发身份路径
    expect(LocalUploadRequest.latest?.headers.has("X-Dev-User-Id")).toBe(false);
  });

  it.each(["customer-session-token-1", "web-session:test-managed-csrf"])(
    "uses the customer credential and browser transport when needed for API uploads (%s)",
    async (sessionToken) => {
      class ManagedUploadRequest {
        static latest: ManagedUploadRequest | null = null;
        headers = new Map<string, string>();
        onerror: (() => void) | null = null;
        onload: (() => void) | null = null;
        ontimeout: (() => void) | null = null;
        status = 204;
        timeout = 0;
        upload: { onprogress: ((event: ProgressEvent) => void) | null } = {
          onprogress: null,
        };

        constructor() {
          ManagedUploadRequest.latest = this;
        }

        open() {}
        setRequestHeader(name: string, value: string) {
          this.headers.set(name, value);
        }
        send() {
          this.onload?.();
        }
      }

      vi.stubGlobal("XMLHttpRequest", ManagedUploadRequest);
      // CW-015: 即使设置了 internalAccessToken，也不应该使用它
      setInternalAccessToken("internal-token-1");
      setCustomerSessionToken(sessionToken);

      try {
        await uploadReferenceVideo(
          {
            asset_id: "asset-1",
            project_id: "project-1",
            storage_key: "projects/project-1/reference.mp4",
            method: "PUT",
            url: "http://127.0.0.1:8000/api/assets/local-objects/projects/project-1/reference.mp4",
            headers: { "Content-Type": "video/mp4" },
            expires_at: "2030-01-01T00:00:00Z",
          },
          new File(["video"], "reference.mp4", { type: "video/mp4" }),
          vi.fn(),
        );
      } finally {
        setInternalAccessToken(null);
        setCustomerSessionToken(null);
      }

      // CW-015: 正式客户构建只使用 customerSessionToken
      expect(ManagedUploadRequest.latest?.headers.get("Authorization")).toBe(
        `Bearer ${sessionToken}`,
      );
      expect(ManagedUploadRequest.latest?.headers.get("X-Customer-Web")).toBe(
        sessionToken.startsWith("web-session:") ? "1" : undefined,
      );
      expect(ManagedUploadRequest.latest?.headers.has("X-Dev-User-Id")).toBe(
        false,
      );
    },
  );

  it("emits the unified session-expired event when a local upload returns 401", async () => {
    class UnauthorizedUploadRequest {
      static latest: UnauthorizedUploadRequest | null = null;
      headers = new Map<string, string>();
      onerror: (() => void) | null = null;
      onload: (() => void) | null = null;
      ontimeout: (() => void) | null = null;
      status = 401;
      timeout = 0;
      upload: { onprogress: ((event: ProgressEvent) => void) | null } = {
        onprogress: null,
      };

      constructor() {
        UnauthorizedUploadRequest.latest = this;
      }

      open() {}
      setRequestHeader(name: string, value: string) {
        this.headers.set(name, value);
      }
      send() {
        this.onload?.();
      }
    }

    const onSessionExpired = vi.fn();
    window.addEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
    vi.stubGlobal("XMLHttpRequest", UnauthorizedUploadRequest);

    await expect(
      uploadReferenceVideo(
        {
          asset_id: "asset-1",
          project_id: "project-1",
          storage_key: "projects/project-1/reference.mp4",
          method: "PUT",
          url: "http://127.0.0.1:8000/api/assets/local-objects/projects/project-1/reference.mp4",
          headers: { "Content-Type": "video/mp4" },
          expires_at: "2030-01-01T00:00:00Z",
        },
        new File(["video"], "reference.mp4", { type: "video/mp4" }),
        vi.fn(),
      ),
    ).rejects.toThrow("登录已失效，请重新进入工作台。");

    expect(onSessionExpired).toHaveBeenCalledOnce();
    window.removeEventListener(SESSION_EXPIRED_EVENT, onSessionExpired);
  });
});

describe("长视频任务模式查询", () => {
  it.each(["prompt", "storyboard"] as const)(
    "按 %s 模式恢复最近任务",
    async (mode) => {
      const fetchMock = vi
        .fn()
        .mockResolvedValue({ ok: true, json: async () => null });
      vi.stubGlobal("fetch", fetchMock);
      await expect(
        getLatestReplicaPromptTask("project/one", mode),
      ).resolves.toBeNull();
      expect(String(fetchMock.mock.calls[0][0])).toContain(
        `/api/projects/project%2Fone/replica-prompt-tasks/latest?mode=${mode}`,
      );
    },
  );
});

describe("deduplicated oral materials", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });
  it.each(["video/mp4", "audio/mpeg"])(
    "resolves %s without an empty-method upload or duplicate completion",
    async (type) => {
      const item = { id: "asset:reused", asset_id: "reused", status: "ready" };
      const fetchMock = vi
        .fn()
        .mockResolvedValue({ ok: true, json: async () => ({ items: [item] }) });
      const xhr = vi.fn();
      vi.stubGlobal("fetch", fetchMock);
      vi.stubGlobal("XMLHttpRequest", xhr);
      const intent = {
        material_id: "asset:reused",
        asset_id: "reused",
        storage_key: "reused",
        method: "",
        url: "",
        headers: {},
        expires_at: "",
        upload_required: false,
      };
      expect(
        await putMaterial(
          intent,
          new File(["source"], "source", { type }),
          vi.fn(),
        ),
      ).toEqual(item);
      expect(xhr).not.toHaveBeenCalled();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(String(fetchMock.mock.calls[0][0])).toContain(
        "/materials/resolve",
      );
    },
  );
});

// 2026-11-11 共享文案缓存退役：fetchViralCopy / claimViralCopy 的端点用例已随
// claim 交付链路删除，正文统一随本人 script-from-audio 任务直出。
