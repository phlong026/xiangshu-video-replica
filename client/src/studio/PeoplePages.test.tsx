import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { measureStudio } from "../test/measureStudio";
import { createReviewData } from "./fixtures";
import { PeoplePage, PersonPage } from "./PeoplePages";
import type { StudioData } from "./types";

const api = vi.hoisted(() => ({
  archiveSimpleCharacterIdentity: vi.fn(),
  capturePromptSession: vi.fn<() => () => boolean>(() => () => true),
  customerVisibleErrorMessage: vi.fn(
    (_cause: unknown, fallback: string) => fallback,
  ),
  completeMaterialUpload: vi.fn(),
  putMaterial: vi.fn(),
  repairOralAvatarCompatibility: vi.fn(),
  confirmOralVoice: vi.fn(),
  createMaterialUploadIntent: vi.fn(),
  createOralAvatarClone: vi.fn(),
  createOralConsent: vi.fn(),
  createOralVoiceClone: vi.fn(),
  deleteOralAvatar: vi.fn(),
  deleteOralVoice: vi.fn(),
  downloadMaterialAsset: vi.fn(),
  refreshOralAvatar: vi.fn(),
  refreshOralVoice: vi.fn(),
  updateOralVoiceSettings: vi.fn(),
  listOralAvatars: vi.fn(),
  listOralVoices: vi.fn(),
  renameOralAvatar: vi.fn(),
  renameOralVoice: vi.fn(),
  deleteSimpleCharacterIdentity: vi.fn(),
  deleteSimpleSceneLook: vi.fn(),
  updateSimpleCharacterProfile: vi.fn(),
  uploadMaterial: vi.fn(),
  getLatestSceneLookTask: vi.fn(async () => null),
  listCharacterSceneLooks: vi.fn(async () => []),
  createCharacterSceneLook: vi.fn(),
  waitForCharacterSheetTask: vi.fn(),
  getCachedCharacterAssetUrl: vi.fn(async () => ({ url: "/scene.png" })),
}));
const live = vi.hoisted(() => ({
  loadMorePeople: vi.fn(),
  loadPersonAssets: vi.fn(),
  readAudioDuration: vi.fn(async () => 30),
  loadStudioVoice: vi.fn(),
  uploadStudioMaterial: vi.fn(),
  validateOralAudioFile: vi.fn(),
}));

vi.mock("../api", async (original) => ({
  ...(await original<typeof import("../api")>()),
  ...api,
}));
vi.mock("./live", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ...live,
}));
const oralLive = live;

const navigate = vi.fn();
const patchDraft = vi.fn();
const notify = vi.fn();
const refresh = vi.fn();
const updateData = vi.fn();
const openPicker = vi.fn();
const openLive = vi.fn();
let currentPage = "people";
let selectedPersonId: string | undefined = "p1";
let returnTo: string | undefined;
let review = true;
let currentRole: "customer" | "employee" | "auditor" = "customer";
let currentUserId = "current-user";
let draft: Record<string, string | undefined> = {};
let pagination: Record<string, unknown> | undefined;
let studioDataOverride: StudioData | undefined;
let voiceSourceUses: string[] | undefined = ["voice_clone"];

function VoiceStateHarness({ initialData }: { initialData: StudioData }) {
  const [data, setData] = useState(initialData);
  studioDataOverride = data;
  updateData.mockImplementation(setData);
  return <PersonPage />;
}

function PeopleStateHarness({ initialData }: { initialData: StudioData }) {
  const [data, setData] = useState(initialData);
  studioDataOverride = data;
  updateData.mockImplementation(setData);
  return <PeoplePage />;
}

function portraitData() {
  const data = createReviewData();
  data.people = [
    {
      ...data.people[0],
      id: "p1",
      name: "测试人物",
      portrait: "/expired.png",
      portraitAssetId: "face1",
    },
    {
      ...data.people[1],
      id: "p2",
      name: "其他人物",
      portrait: "/other.png",
      portraitAssetId: "face2",
    },
  ];
  return data;
}

function voicePollingData() {
  const data = createReviewData();
  data.people = [
    {
      ...data.people[0],
      id: "p1",
      voices: [
        {
          id: "voice-running",
          name: "克隆中音色",
          status: "RUNNING",
          confirmed: false,
        },
        {
          id: "other-voice",
          name: "其它声音",
          status: "READY",
          confirmed: true,
          url: "/other.mp3",
        },
      ],
    },
    { ...data.people[1], id: "p2" },
  ];
  return data;
}

function tunableVoiceData(speechRate = 1) {
  const data = createReviewData();
  data.people = [
    {
      ...data.people[0],
      id: "p1",
      voices: [
        {
          id: "voice-tune",
          name: "可调音色",
          status: "READY",
          confirmed: true,
          url: "/tune.mp3",
          language: "zh_sichuanese",
          speechRate,
          volume: 1,
          pitch: 1,
        },
      ],
    },
  ];
  return data;
}

vi.mock("./context", () => ({
  useStudio: () => ({
    state: { page: currentPage, selectedPersonId, returnTo, draft },
    data: studioDataOverride ?? {
      loading: false,
      errors: [],
      people: [
        {
          id: "p1",
          name: "测试人物",
          role: "乡墅设计师",
          portrait: "/people/test-person.png",
          version: 1,
          scope: "乡墅方案",
          audience: "准备建房的家庭",
          expression: "专业",
          sceneLookCount: 1,
          photoIds: ["scene"],
          avatars: [
            {
              id: "avatar-1",
              name: "测试分身",
              imageId: "avatar-image",
              ready: true,
              origin: "视频制作",
              duration: "00:30",
            },
            {
              id: "avatar-pending",
              name: "制作中分身",
              imageId: "avatar-image",
              ready: false,
              status: "PENDING",
              origin: "视频制作",
              duration: "制作中",
            },
            {
              id: "avatar-unknown",
              name: "待核对分身",
              imageId: "avatar-image",
              ready: false,
              status: "RUNNING",
              submissionState: "SUBMISSION_UNKNOWN",
              origin: "照片制作",
              duration: "提交结果待核对",
            },
          ],
          voices: [
            {
              id: "voice-ok",
              name: "已确认音色",
              confirmed: true,
            },
            {
              id: "voice-pending",
              name: "待确认音色",
              confirmed: false,
              status: "READY",
              url: "/voice-preview.mp3",
              demoAssetId: "voice-demo",
            },
            {
              id: "voice-running",
              name: "克隆中音色",
              confirmed: false,
              status: "RUNNING",
            },
            {
              id: "voice-archiving",
              name: "待归档音色",
              confirmed: false,
              status: "READY",
            },
            {
              id: "voice-unknown",
              name: "待核对音色",
              confirmed: false,
              status: "RUNNING",
              submissionState: "SUBMISSION_UNKNOWN",
            },
          ],
        },
        {
          id: "p2",
          name: "其他人物",
          role: "项目经理",
          portrait: "/people/other-person.png",
          version: 1,
          scope: "施工管理",
          audience: "在建家庭",
          expression: "清晰",
          sceneLookCount: 0,
          photoIds: ["other-scene"],
          avatars: [],
          voices: [],
        },
      ],
      assets: [
        {
          id: "avatar-image",
          name: "分身封面",
          kind: "image",
          url: "/avatar.png",
          group: "口播分身",
          source: "人物库",
          saved: true,
        },
        {
          id: "sheet",
          name: "基础五视图",
          kind: "image",
          url: "/five-views.png",
          group: "人物素材",
          personId: "p1",
          composite: true,
          source: "人物库",
          saved: true,
        },
        {
          id: "scene",
          name: "庭院讲解",
          kind: "image",
          url: "/scene.png",
          group: "人物素材",
          personId: "p1",
          source: "人物库场景造型",
          saved: true,
        },
        {
          id: "other-scene",
          name: "其他人物场景照",
          kind: "image",
          url: "/other-scene.png",
          group: "人物素材",
          personId: "p2",
          source: "AI生成",
          saved: true,
        },
        {
          id: "voice-source",
          name: "张工录音样本",
          kind: "audio",
          url: "/voice-source.mp3",
          allowedUses: voiceSourceUses,
          group: "声音素材",
          personId: "p1",
          source: "用户上传",
          saved: true,
        },
      ],
      pagination,
      videos: [],
      tasks: [],
      projects: [],
    },
    review,
    user: {
      id: currentUserId,
      username: "current-user",
      display_name: "Current User",
      role: currentRole,
    },
    navigate,
    patchDraft,
    patchState: vi.fn(),
    updateData,
    notify,
    openPicker,
    openLive,
    requestGeneration: vi.fn(),
    saveDraft: vi.fn(),
    refresh,
  }),
}));

describe("PeoplePages", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  beforeEach(() => {
    currentPage = "people";
    selectedPersonId = "p1";
    returnTo = undefined;
    review = true;
    currentRole = "customer";
    currentUserId = "current-user";
    api.capturePromptSession.mockImplementation(() => () => true);
    draft = {};
    voiceSourceUses = ["voice_clone"];
    pagination = undefined;
    studioDataOverride = undefined;
    navigate.mockClear();
    patchDraft.mockClear();
    notify.mockClear();
    refresh.mockClear();
    updateData.mockReset();
    openPicker.mockClear();
    openLive.mockClear();
    vi.clearAllMocks();
    api.getCachedCharacterAssetUrl
      .mockReset()
      .mockResolvedValue({ url: "/scene.png" });
    oralLive.readAudioDuration.mockResolvedValue(30);
    oralLive.validateOralAudioFile.mockImplementation((file: File) =>
      file.name.toLowerCase().endsWith(".mp3")
        ? undefined
        : "仅支持 MP3 音频。",
    );
    oralLive.uploadStudioMaterial.mockResolvedValue({
      id: "audio-upload",
      name: "voice.mp3",
      kind: "audio",
      group: "声音克隆样本",
      source: "我的上传",
      saved: true,
      allowedUses: ["voice_clone"],
    });
    api.putMaterial.mockImplementation(
      async (intent, file, onProgress, signal, onBeforeComplete) => {
        await api.uploadMaterial(intent, file, onProgress, signal);
        onBeforeComplete?.();
        return api.completeMaterialUpload(intent.asset_id);
      },
    );
  });

  it("封面失效只自动重签本人物一次，新图片再次失败后改为手动重试", async () => {
    review = false;
    api.getCachedCharacterAssetUrl.mockReset();
    api.getCachedCharacterAssetUrl
      .mockResolvedValueOnce({ url: "/renewed.png" })
      .mockResolvedValueOnce({ url: "/manual-retry.png" });
    render(<PeopleStateHarness initialData={portraitData()} />);
    fireEvent.error(screen.getByAltText("测试人物形象"));
    await waitFor(() =>
      expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
        "src",
        "/renewed.png",
      ),
    );
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledExactlyOnceWith(
      "face1",
    );
    expect(screen.getByAltText("其他人物形象")).toHaveAttribute(
      "src",
      "/other.png",
    );
    fireEvent.error(screen.getByAltText("测试人物形象"));
    const retry = await screen.findByRole("button", {
      name: "重试测试人物图片",
    });
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(1);
    fireEvent.click(retry);
    await waitFor(() =>
      expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
        "src",
        "/manual-retry.png",
      ),
    );
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(2);
    expect(refresh).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
  });

  it("有封面资产但未取到URL时提供手动恢复，无资产号保持空态", async () => {
    review = false;
    const data = portraitData();
    data.people[0].portrait = undefined;
    data.people[1].portrait = undefined;
    data.people[1].portraitAssetId = undefined;
    api.getCachedCharacterAssetUrl.mockResolvedValue({ url: "/available.png" });
    render(<PeopleStateHarness initialData={data} />);
    expect(api.getCachedCharacterAssetUrl).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "重试其他人物图片" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试测试人物图片" }));
    await waitFor(() =>
      expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
        "src",
        "/available.png",
      ),
    );
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledExactlyOnceWith(
      "face1",
    );
  });

  it("局部重签失败保留手动重试，不自动循环或弹全局错误", async () => {
    review = false;
    api.getCachedCharacterAssetUrl.mockReset();
    api.getCachedCharacterAssetUrl
      .mockRejectedValueOnce(new Error("签名暂不可读"))
      .mockResolvedValueOnce({ url: "/recovered.png" });
    render(<PeopleStateHarness initialData={portraitData()} />);
    fireEvent.error(screen.getByAltText("测试人物形象"));
    const retry = await screen.findByRole("button", {
      name: "重试测试人物图片",
    });
    expect(screen.getByRole("status")).toHaveTextContent("图片暂时无法加载");
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(1);
    fireEvent.click(retry);
    await waitFor(() =>
      expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
        "src",
        "/recovered.png",
      ),
    );
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
  });

  it("重签返回相同URL也重新加载预览，自动重试预算保持一次", async () => {
    review = false;
    api.getCachedCharacterAssetUrl.mockReset();
    api.getCachedCharacterAssetUrl.mockResolvedValue({ url: "/expired.png" });
    render(<PeopleStateHarness initialData={portraitData()} />);
    const firstImage = screen.getByAltText("测试人物形象");
    fireEvent.error(firstImage);
    await waitFor(() =>
      expect(screen.getByAltText("测试人物形象")).not.toBe(firstImage),
    );
    expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
      "src",
      "/expired.png",
    );
    fireEvent.error(screen.getByAltText("测试人物形象"));
    await screen.findByRole("button", { name: "重试测试人物图片" });
    expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledExactlyOnceWith(
      "face1",
    );
  });

  it.each(["account", "asset", "url", "session"])(
    "封面重签迟到时忽略已变化的%s，不污染新状态",
    async (changedScope) => {
      review = false;
      let resolve!: (value: { url: string }) => void;
      api.getCachedCharacterAssetUrl.mockReset();
      api.getCachedCharacterAssetUrl.mockReturnValue(
        new Promise((done) => {
          resolve = done;
        }),
      );
      let sessionActive = true;
      api.capturePromptSession.mockImplementation(() => () => sessionActive);
      const mounted = render(
        <PeopleStateHarness initialData={portraitData()} />,
      );
      fireEvent.error(screen.getByAltText("测试人物形象"));
      expect(api.getCachedCharacterAssetUrl).toHaveBeenCalledExactlyOnceWith(
        "face1",
      );
      if (changedScope === "account") {
        currentUserId = "other-user";
        mounted.rerender(<PeopleStateHarness initialData={portraitData()} />);
      } else if (changedScope === "session") {
        sessionActive = false;
      } else {
        act(() =>
          updateData((current: StudioData) => ({
            ...current,
            people: current.people.map((person) =>
              person.id === "p1"
                ? {
                    ...person,
                    portrait: "/replacement.png",
                    portraitAssetId:
                      changedScope === "asset"
                        ? "new-face"
                        : person.portraitAssetId,
                  }
                : person,
            ),
          })),
        );
      }
      if (changedScope === "url")
        fireEvent.error(screen.getByAltText("测试人物形象"));
      updateData.mockClear();
      await act(async () => resolve({ url: "/late-old-session.png" }));
      if (changedScope === "session" || changedScope === "url")
        expect(
          screen.getByRole("button", { name: "重试测试人物图片" }),
        ).toBeEnabled();
      expect(updateData).not.toHaveBeenCalled();
      expect(
        studioDataOverride?.people.find((person) => person.id === "p1")
          ?.portrait,
      ).toBe(
        changedScope === "asset" || changedScope === "url"
          ? "/replacement.png"
          : "/expired.png",
      );
      expect(refresh).not.toHaveBeenCalled();
      expect(notify).not.toHaveBeenCalled();
    },
  );

  it("人物场景照片尚未读取时显示未知而不是零张", () => {
    review = false;
    render(<PeoplePage />);
    expect(screen.getAllByText("形象照片数量未知")).toHaveLength(2);
    expect(screen.queryByText("✓ 形象照片 0 张")).toBeNull();
  });

  it("人物定位长内容支持多行编辑且保留换行提交", async () => {
    currentPage = "person-ip";
    review = false;
    render(<PersonPage />);
    const scope = screen.getByLabelText("服务范围");
    expect(scope.tagName).toBe("TEXTAREA");
    fireEvent.change(scope, {
      target: { value: "方案设计\n施工管理\n交付验收" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存 IP 定位" }));
    await waitFor(() =>
      expect(api.updateSimpleCharacterProfile).toHaveBeenCalledWith(
        "p1",
        expect.objectContaining({
          service_scope: "方案设计\n施工管理\n交付验收",
        }),
      ),
    );
  });

  it("删除人物需二次确认，并逐条列出会被连带删除的内容", async () => {
    // 后端 DELETE /api/simple-characters/identities/{id} 是**级联硬删**：
    // oral_avatars / oral_voices 对 person_identities 的外键是 ON DELETE
    // CASCADE，口播成片与声音试听样例的 asset 行也在删除清单内，最后还会清理
    // 对象存储。用户点一次就不可撤销，因此弹窗必须把范围说清楚。
    review = false;
    api.deleteSimpleCharacterIdentity.mockResolvedValue(undefined);
    render(<PeoplePage />);

    const card = screen.getByText("测试人物").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    // 确认前不得触达后端
    expect(api.deleteSimpleCharacterIdentity).not.toHaveBeenCalled();

    const dialog = await screen.findByText(/确定删除人物「测试人物」吗/);
    const text = dialog.closest("div")?.textContent ?? "";
    expect(text).toMatch(/口播分身/);
    expect(text).toMatch(/声音/);
    expect(text).toMatch(/不可撤销/);
    expect(text).toMatch(/只删除人物，保留素材/);

    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() =>
      expect(api.deleteSimpleCharacterIdentity).toHaveBeenCalledWith("p1", {
        keepAssets: false,
        removeProjectRefs: false,
      }),
    );
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it("选择「保留素材」并勾选移除项目选用时按选项调用删除接口", async () => {
    review = false;
    api.deleteSimpleCharacterIdentity.mockResolvedValue(undefined);
    render(<PeoplePage />);

    const card = screen.getByText("测试人物").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    fireEvent.click(
      await screen.findByRole("radio", { name: /只删除人物，保留素材/ }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", { name: "同时移除项目选用记录" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));

    await waitFor(() =>
      expect(api.deleteSimpleCharacterIdentity).toHaveBeenCalledWith("p1", {
        keepAssets: true,
        removeProjectRefs: true,
      }),
    );
    await waitFor(() =>
      expect(notify).toHaveBeenCalledWith(
        expect.stringContaining("素材已保留在素材库"),
      ),
    );
  });

  it("人物有账务历史时删除失败，原因留在对话框内而非被遮罩盖住的 toast", async () => {
    // 删除失败原因必须在模态框内显示：全局 toast 会被原生 dialog 的遮罩盖住，
    // 用户会误以为点击没有反应。后端中文原因原样透出。
    review = false;
    const failure = new Error(
      "人物已产生口播账务历史，为保留对账记录不可删除。",
    ) as Error & { code?: string };
    failure.code = "IDENTITY_DELETE_HAS_BILLING_HISTORY";
    api.deleteSimpleCharacterIdentity.mockRejectedValue(failure);
    api.customerVisibleErrorMessage.mockImplementationOnce(
      (cause: unknown, fallback: string) =>
        cause instanceof Error && cause.message.trim()
          ? cause.message.trim()
          : fallback,
    );
    render(<PeoplePage />);

    const card = screen.getByText("测试人物").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));

    await waitFor(() =>
      expect(screen.getByTestId("person-delete-error")).toHaveTextContent(
        "人物已产生口播账务历史，为保留对账记录不可删除。",
      ),
    );
    // 有账务历史时给出归档替代入口，并且失败不走全局提示。
    expect(
      screen.getByRole("button", { name: "改为归档人物" }),
    ).toBeInTheDocument();
    expect(notify).not.toHaveBeenCalled();
    expect(refresh).not.toHaveBeenCalled();
  });

  it("有账务历史时可改为归档，归档后刷新列表从人物库移除", async () => {
    review = false;
    const failure = new Error(
      "人物已产生口播账务历史，为保留对账记录不可删除。",
    ) as Error & { code?: string };
    failure.code = "IDENTITY_DELETE_HAS_BILLING_HISTORY";
    api.deleteSimpleCharacterIdentity.mockRejectedValue(failure);
    api.customerVisibleErrorMessage.mockImplementationOnce(
      (cause: unknown, fallback: string) =>
        cause instanceof Error && cause.message.trim()
          ? cause.message.trim()
          : fallback,
    );
    api.archiveSimpleCharacterIdentity.mockResolvedValue(undefined);
    render(<PeoplePage />);

    const card = screen.getByText("测试人物").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    const archiveButton = await screen.findByRole("button", {
      name: "改为归档人物",
    });
    fireEvent.click(archiveButton);

    await waitFor(() =>
      expect(api.archiveSimpleCharacterIdentity).toHaveBeenCalledWith("p1"),
    );
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(notify).toHaveBeenCalledWith(expect.stringContaining("已归档"));
  });

  it("审核模式删除人物不调用后端", async () => {
    review = true;
    render(<PeoplePage />);

    const card = screen.getByText("测试人物").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));

    await waitFor(() => expect(notify).toHaveBeenCalled());
    expect(api.deleteSimpleCharacterIdentity).not.toHaveBeenCalled();
  });

  it("renders the people library and its primary empty-safe actions", () => {
    render(<PeoplePage />);
    expect(screen.getByRole("heading", { name: "人物库" })).toBeInTheDocument();
    expect(screen.getByText("测试人物")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "新增人物" }),
    ).toBeInTheDocument();
    expect(screen.getByAltText("测试人物形象")).toHaveAttribute(
      "src",
      "/people/test-person.png",
    );
  });

  it("形象照入口定位当前人物，AI 按钮直接展开场景参数而不返回列表", async () => {
    currentPage = "person-photos";
    review = false;
    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "管理形象照" }));
    expect(openLive).toHaveBeenCalledWith("characters", {
      identityId: "p1",
      tab: "base",
    });
    openLive.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "AI 生成场景照" }));
    expect(await screen.findByLabelText("场景名称")).toBeInTheDocument();
    expect(screen.getByLabelText("场景描述")).toBeInTheDocument();
    expect(screen.getByLabelText("服装描述")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
    expect(openLive).not.toHaveBeenCalled();
    expect(api.createCharacterSceneLook).not.toHaveBeenCalled();
  });

  it("未知提交态明确警示且不提供普通刷新动作", () => {
    currentPage = "person-avatars";
    const avatarView = render(<PersonPage />);
    const avatar = screen.getByText("待核对分身").closest("article");
    expect(avatar).not.toBeNull();
    expect(
      within(avatar as HTMLElement).getByText(/禁止重复提交/),
    ).toBeInTheDocument();
    expect(
      within(avatar as HTMLElement).queryByRole("button", {
        name: "刷新制作状态",
      }),
    ).not.toBeInTheDocument();

    avatarView.unmount();
    currentPage = "person-voices";
    render(<PersonPage />);
    const voice = screen.getByText("待核对音色").closest("article");
    expect(voice).not.toBeNull();
    expect(
      within(voice as HTMLElement).getByText(/禁止重复提交/),
    ).toBeInTheDocument();
    expect(
      within(voice as HTMLElement).queryByRole("button", {
        name: "刷新克隆状态",
      }),
    ).not.toBeInTheDocument();
  });

  it("人物库不渲染角色筛选栏，人物完整列出", () => {
    render(<PeoplePage />);
    expect(screen.queryByRole("button", { name: "全部" })).toBeNull();
    expect(screen.queryByRole("button", { name: "乡墅设计师" })).toBeNull();
    expect(screen.queryByRole("button", { name: "项目负责人" })).toBeNull();
    expect(screen.queryByRole("button", { name: "客户经理" })).toBeNull();
    expect(screen.getByText("测试人物")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "人物库" })).toBeInTheDocument();
  });

  it("人物和场景分别按服务端 total 加载下一页", async () => {
    review = false;
    pagination = {
      people: { nextCursor: "people-next", total: 9 },
      scenes: { p1: { loaded: 1, total: 13 } },
    };
    live.loadMorePeople.mockResolvedValue({
      people: [],
      assets: [],
      errors: [],
      nextCursor: null,
      total: 9,
    });
    live.loadPersonAssets.mockResolvedValue({
      assets: [],
      errors: [],
      loaded: 13,
      total: 13,
    });

    const peopleView = render(<PeoplePage />);
    fireEvent.click(screen.getByRole("button", { name: "加载更多人物" }));
    expect(live.loadMorePeople).toHaveBeenCalledWith("people-next");
    peopleView.unmount();

    currentPage = "person-photos";
    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "加载更多场景" }));
    expect(live.loadPersonAssets).toHaveBeenCalledWith("p1", 1);
  });

  it("场景下一页失败后保留原计数并可重试追加末条", async () => {
    review = false;
    currentPage = "person-photos";
    pagination = { scenes: { p1: { loaded: 12, total: 13 } } };
    live.loadPersonAssets
      .mockRejectedValueOnce(new Error("scene page failed"))
      .mockResolvedValueOnce({
        assets: [
          {
            id: "scene-13",
            name: "第十三场景",
            kind: "image",
            group: "场景形象照",
            personId: "p1",
            source: "人物库场景造型",
            saved: true,
          },
        ],
        errors: [],
        loaded: 13,
        total: 13,
      });

    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "加载更多场景" }));
    await waitFor(() =>
      expect(notify).toHaveBeenCalledWith("加载更多场景失败，请重试。"),
    );
    expect(updateData).not.toHaveBeenCalled();
    expect(screen.getByText("已加载 12 / 13 套场景")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "加载更多场景" }));
    await waitFor(() => expect(updateData).toHaveBeenCalledOnce());
    const update = updateData.mock.calls[0]?.[0];
    const current = {
      assets: [],
      people: [{ id: "p1", photoIds: [] }],
      errors: [],
      pagination: { scenes: { p1: { loaded: 12, total: 13 } } },
    };
    const next = update(current);
    expect(
      next.assets.filter((asset: { id: string }) => asset.id === "scene-13"),
    ).toHaveLength(1);
    expect(next.pagination.scenes.p1).toEqual({ loaded: 13, total: 13 });
  });

  it("renders the IP tab without exposing authorization settings", () => {
    render(<PersonPage />);
    expect(
      screen.getByRole("heading", { name: "身份与业务" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("授权与状态")).not.toBeInTheDocument();
  });

  it("keeps the five views as one composite image and lists scene photos separately", () => {
    currentPage = "person-photos";
    render(<PersonPage />);
    expect(screen.getByAltText("五视图合成图")).toBeInTheDocument();
    expect(screen.getByText("基础五视图 · 1 张合成图")).toBeInTheDocument();
  });

  it("形象照片保留人物置换但不提供口播分身入口", () => {
    currentPage = "person-photos";
    render(<PersonPage />);
    expect(screen.queryByRole("button", { name: "制作口播分身" })).toBeNull();
    expect(screen.getByRole("button", { name: "用于人物置换" })).toBeEnabled();
  });

  it("场景造型卡提供删除：确认后调删除接口并刷新场景", async () => {
    review = false;
    currentPage = "person-photos";
    api.deleteSimpleSceneLook.mockReset().mockResolvedValue(undefined);
    live.loadPersonAssets.mockReset().mockResolvedValue({
      assets: [],
      errors: [],
      loaded: 0,
      total: 0,
    });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);

    render(<PersonPage />);

    fireEvent.click(await screen.findByRole("button", { name: "删除" }));
    expect(confirmSpy).toHaveBeenCalledWith(
      expect.stringContaining("庭院讲解"),
    );
    await waitFor(() =>
      expect(api.deleteSimpleSceneLook).toHaveBeenCalledWith("p1", "scene"),
    );
    await waitFor(() => expect(live.loadPersonAssets).toHaveBeenCalled());
    expect(notify).toHaveBeenCalledWith("场景造型已删除。");
    confirmSpy.mockRestore();
  });

  it("场景造型删除取消时不调删除接口", async () => {
    review = false;
    currentPage = "person-photos";
    api.deleteSimpleSceneLook.mockReset();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);

    render(<PersonPage />);

    fireEvent.click(await screen.findByRole("button", { name: "删除" }));
    expect(confirmSpy).toHaveBeenCalled();
    expect(api.deleteSimpleSceneLook).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it("视频分身创建不读取草稿中的照片", () => {
    currentPage = "person-avatars";
    draft = { ipId: "p1", imageId: "scene" };
    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "上传视频创建分身" }));
    expect(screen.queryByText("已选：场景形象")).toBeNull();
    expect(screen.queryByRole("button", { name: "用形象照片制作" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "开始制作视频分身" }),
    ).toBeDisabled();
  });

  it("does not present an unconfirmed voice as selectable", () => {
    currentPage = "person-voices";
    render(<PersonPage />);
    const card = screen.getByText("待确认音色").closest("article");
    expect(card).not.toBeNull();
    expect(
      within(card as HTMLElement).getByText("待试听确认，暂不可选用"),
    ).toBeInTheDocument();
    expect(
      within(card as HTMLElement).getByRole("button", {
        name: "确认使用此声音",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "使用此分身" }),
    ).not.toBeInTheDocument();
  });

  it("试听 does not select a confirmed voice, while 使用此声音 does", () => {
    currentPage = "person-voices";
    render(<PersonPage />);
    expect(
      screen.getByRole("button", { name: "已确认音色试听尚未就绪" }),
    ).toBeDisabled();
    expect(patchDraft).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    screen.getByRole("button", { name: "使用此声音" }).click();
    expect(patchDraft).toHaveBeenCalledWith({
      ipId: "p1",
      voiceId: "voice-ok",
    });
    expect(navigate).toHaveBeenCalledWith("oral", {
      selectedPersonId: "p1",
      returnTo: undefined,
    });
  });

  it("returns to the originating creation page and clears the return context", () => {
    currentPage = "person-voices";
    returnTo = "oral";
    render(<PersonPage />);
    screen.getByRole("button", { name: /返回创作/ }).click();
    expect(navigate).toHaveBeenCalledWith("oral", {
      returnTo: undefined,
    });
  });

  it("renders each ready avatar from its linked asset URL", () => {
    currentPage = "person-avatars";
    render(<PersonPage />);
    expect(screen.getByAltText("测试分身")).toHaveAttribute(
      "src",
      "/avatar.png",
    );
  });

  it("正式模式会把 IP 定位保存到后端", async () => {
    currentPage = "person-ip";
    review = false;
    api.updateSimpleCharacterProfile.mockResolvedValue({});

    render(<PersonPage />);
    screen.getByRole("button", { name: "保存 IP 定位" }).click();

    expect(api.updateSimpleCharacterProfile).toHaveBeenCalledWith("p1", {
      display_name: "测试人物",
      role: "乡墅设计师",
      service_scope: "乡墅方案",
      target_audience: "准备建房的家庭",
      expression_style: "专业",
      audience_needs: "",
      factual_background: "",
      sample_script: "",
      forbidden_claims: "",
    });
  });

  it.each([undefined, ["oral_audio"]])(
    "不把未验证为声音样本的历史音频带入克隆表单：%s",
    (allowedUses) => {
      currentPage = "person-voices";
      review = false;
      voiceSourceUses = allowedUses;
      draft = { ipId: "p1", audioId: "voice-source" };
      render(<PersonPage />);
      fireEvent.click(screen.getByRole("button", { name: "克隆新声音" }));
      expect(screen.getByText("请先选择声音样本。")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "开始克隆" })).toBeDisabled();
      expect(api.createOralConsent).not.toHaveBeenCalled();
    },
  );

  it("用已选音频提交声音克隆", async () => {
    currentPage = "person-voices";
    review = false;
    draft = { ipId: "p1", audioId: "voice-source" };
    api.createOralVoiceClone.mockResolvedValue({
      id: "voice-new",
      status: "RUNNING",
    });
    api.createOralConsent.mockResolvedValue({ id: "consent-voice" });

    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    screen.getByRole("checkbox", { name: "确认声音克隆授权" }).click();
    screen.getByRole("button", { name: "开始克隆" }).click();

    expect(api.createOralConsent).toHaveBeenCalledWith({
      identityId: "p1",
      sourceAssetId: "voice-source",
      purpose: "VOICE",
    });
    await vi.waitFor(() =>
      expect(api.createOralVoiceClone).toHaveBeenCalledWith({
        identityId: "p1",
        title: "测试人物本人音色",
        sourceAssetId: "voice-source",
        consentId: "consent-voice",
        idempotencyKey: expect.any(String),
        language: "zh",
      }),
    );
    await vi.waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it("按所选方言提交声音克隆", async () => {
    currentPage = "person-voices";
    review = false;
    draft = { ipId: "p1", audioId: "voice-source" };
    api.createOralVoiceClone.mockResolvedValue({
      id: "voice-new",
      status: "RUNNING",
    });
    api.createOralConsent.mockResolvedValue({ id: "consent-voice" });

    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "克隆新声音" }));
    const select = screen.getByLabelText("录音里说的是") as HTMLSelectElement;
    expect(select.value).toBe("zh");
    expect(
      within(select)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(
      expect.arrayContaining(["普通话", "粤语", "四川话", "上海话", "武汉话"]),
    );
    fireEvent.change(select, { target: { value: "zh_cantonese" } });
    screen.getByRole("checkbox", { name: "确认声音克隆授权" }).click();
    screen.getByRole("button", { name: "开始克隆" }).click();

    await vi.waitFor(() =>
      expect(api.createOralVoiceClone).toHaveBeenCalledWith(
        expect.objectContaining({ language: "zh_cantonese" }),
      ),
    );
  });

  it("调整声音：档位一键选择，滑块微调，保存后卡片用档位名回显", async () => {
    currentPage = "person-voices";
    review = false;
    api.updateOralVoiceSettings.mockResolvedValue({
      speech_rate: 1.3,
      volume: 0.8,
      pitch: 1,
    });

    render(<VoiceStateHarness initialData={tunableVoiceData()} />);
    expect(
      screen.getByText("四川话 · 语速 标准 · 音量 标准 · 音调 标准"),
    ).toBeInTheDocument();
    // 试听直接在卡片上播放，不再提供下载。
    expect(screen.getByLabelText("可调音色试听")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /下载/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "调整可调音色的声音" }));
    expect(screen.getByText(/说话的快慢/)).toBeInTheDocument();
    expect(screen.getByText(/声音的大小/)).toBeInTheDocument();
    expect(screen.getByText(/声音的高低/)).toBeInTheDocument();

    const quiet = screen.getByRole("button", { name: "音量较轻" });
    expect(quiet).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(quiet);
    expect(quiet).toHaveAttribute("aria-pressed", "true");
    fireEvent.change(screen.getByLabelText("语速微调"), {
      target: { value: "1.3" },
    });
    expect(screen.getByText("自定义 1.3")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await vi.waitFor(() =>
      expect(api.updateOralVoiceSettings).toHaveBeenCalledWith("voice-tune", {
        speechRate: 1.3,
        volume: 0.8,
        pitch: 1,
      }),
    );
    expect(
      await screen.findByText("四川话 · 语速 1.3 · 音量 较轻 · 音调 标准"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存" })).toBeNull();
  });

  it("声音档案按名称走服务端搜索，只显示命中的声音", async () => {
    currentPage = "person-voices";
    review = false;
    api.listOralVoices.mockResolvedValue([{ id: "voice-pending" }]);

    render(<PersonPage />);
    expect(screen.getByText("克隆中音色")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("搜索声音名称"), {
      target: { value: "  待确认 " },
    });

    await vi.waitFor(() =>
      expect(api.listOralVoices).toHaveBeenCalledWith("p1", "待确认"),
    );
    await vi.waitFor(() =>
      expect(screen.queryByText("克隆中音色")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("待确认音色")).toBeInTheDocument();
    expect(
      screen.getByText(
        (_, element) =>
          element?.textContent === "「待确认」找到 1 个声音 · 清空搜索",
      ),
    ).toBeInTheDocument();

    api.listOralVoices.mockResolvedValue([]);
    fireEvent.change(screen.getByLabelText("搜索声音名称"), {
      target: { value: "不存在" },
    });
    expect(
      await screen.findByText("没有找到名称包含「不存在」的声音"),
    ).toBeInTheDocument();

    // 无结果时直接给出「清空搜索」出路，点一下回到完整列表。
    fireEvent.click(screen.getByRole("button", { name: "清空搜索" }));
    expect(await screen.findByText("克隆中音色")).toBeInTheDocument();
    expect(
      (screen.getByLabelText("搜索声音名称") as HTMLInputElement).value,
    ).toBe("");
  });

  it("声音改名：提交服务端并回显新名称", async () => {
    currentPage = "person-voices";
    review = false;
    api.renameOralVoice.mockResolvedValue({ title: "四川话主播" });

    render(<VoiceStateHarness initialData={tunableVoiceData()} />);
    fireEvent.click(screen.getByRole("button", { name: "修改可调音色的名称" }));
    const input = screen.getByLabelText("声音名称") as HTMLInputElement;
    expect(input.value).toBe("可调音色");
    expect(screen.getByRole("button", { name: "保存" })).toBeDisabled();
    fireEvent.change(input, { target: { value: "  四川话主播 " } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await vi.waitFor(() =>
      expect(api.renameOralVoice).toHaveBeenCalledWith(
        "voice-tune",
        "四川话主播",
      ),
    );
    expect(await screen.findByText("四川话主播")).toBeInTheDocument();
    expect(screen.queryByLabelText("声音名称")).toBeNull();
  });

  it("口播分身按名称搜索，审核模式在本地过滤", async () => {
    currentPage = "person-avatars";
    review = true;

    render(<PersonPage />);
    expect(screen.getByText("制作中分身")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("搜索分身名称"), {
      target: { value: "测试" },
    });

    expect(screen.getByText("测试分身")).toBeInTheDocument();
    expect(screen.queryByText("制作中分身")).not.toBeInTheDocument();
    expect(api.listOralAvatars).not.toHaveBeenCalled();
  });

  it("口播分身正式模式按名称走服务端搜索并可改名", async () => {
    currentPage = "person-avatars";
    review = false;
    api.listOralAvatars.mockResolvedValue([{ id: "avatar-pending" }]);
    api.renameOralAvatar.mockResolvedValue({ title: "庭院讲解分身" });

    render(<PersonPage />);
    fireEvent.change(screen.getByLabelText("搜索分身名称"), {
      target: { value: "制作中" },
    });
    await vi.waitFor(() =>
      expect(api.listOralAvatars).toHaveBeenCalledWith("p1", "制作中"),
    );
    await vi.waitFor(() =>
      expect(screen.queryByText("测试分身")).not.toBeInTheDocument(),
    );

    fireEvent.click(
      screen.getByRole("button", { name: "修改制作中分身的名称" }),
    );
    fireEvent.change(screen.getByLabelText("分身名称"), {
      target: { value: "庭院讲解分身" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await vi.waitFor(() =>
      expect(api.renameOralAvatar).toHaveBeenCalledWith(
        "avatar-pending",
        "庭院讲解分身",
      ),
    );
    await vi.waitFor(() => expect(updateData).toHaveBeenCalled());
    await vi.waitFor(() =>
      expect(api.listOralAvatars).toHaveBeenCalledTimes(2),
    );
  });

  it("审核模式改名只更新本地数据，不调用服务端", async () => {
    currentPage = "person-voices";
    review = true;

    render(<VoiceStateHarness initialData={tunableVoiceData()} />);
    fireEvent.click(screen.getByRole("button", { name: "修改可调音色的名称" }));
    fireEvent.change(screen.getByLabelText("声音名称"), {
      target: { value: "演示新名" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    expect(await screen.findByText("演示新名")).toBeInTheDocument();
    expect(api.renameOralVoice).not.toHaveBeenCalled();
  });

  it("调整声音参数：恢复默认，保存失败时保留弹窗并提示", async () => {
    currentPage = "person-voices";
    review = false;
    api.updateOralVoiceSettings.mockRejectedValue(new Error("upstream"));

    render(<VoiceStateHarness initialData={tunableVoiceData(1.5)} />);
    fireEvent.click(screen.getByRole("button", { name: "调整可调音色的声音" }));
    fireEvent.click(screen.getByRole("button", { name: "全部恢复标准" }));
    for (const label of ["语速", "音量", "音调"]) {
      expect(
        (screen.getByLabelText(`${label}微调`) as HTMLInputElement).value,
      ).toBe("1");
      expect(
        screen.getByRole("button", { name: `${label}标准` }),
      ).toHaveAttribute("aria-pressed", "true");
    }
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "保存声音参数失败",
    );
    expect(screen.getByRole("button", { name: "保存" })).toBeEnabled();
    expect(
      screen.getByText("四川话 · 语速 1.5 · 音量 标准 · 音调 标准"),
    ).toBeInTheDocument();
  });

  it("工作台基准：视频分身重试保留授权和幂等键，改名重新授权", async () => {
    currentPage = "person-avatars";
    review = false;
    api.createMaterialUploadIntent.mockResolvedValue({ asset_id: "video" });
    api.putMaterial.mockResolvedValue({ asset_id: "video" });
    api.createOralConsent
      .mockResolvedValueOnce({ id: "first" })
      .mockResolvedValueOnce({ id: "second" });
    api.createOralAvatarClone.mockRejectedValue(new Error("network"));
    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "上传视频创建分身" }));
    fireEvent.change(screen.getByLabelText("选择人物视频"), {
      target: {
        files: [new File(["video"], "own.mp4", { type: "video/mp4" })],
      },
    });
    await screen.findByText("已上传：own.mp4");
    fireEvent.click(screen.getByLabelText("确认分身克隆授权"));
    const submit = screen.getByRole("button", { name: "开始制作视频分身" });
    const send = async () => {
      await act(async () => {
        fireEvent.click(submit);
      });
      expect(submit).toBeEnabled();
    };
    await send();
    const calls = api.createOralAvatarClone.mock.calls;
    const first = calls[0][0];
    expect(first).toMatchObject({
      consentId: "first",
      sourceKind: "VIDEO",
      identityId: "p1",
    });
    await measureStudio("avatar-retry", send, () => ({
      attempts: calls.length,
      consents: api.createOralConsent.mock.calls.length,
    }));
    expect(calls.length).toBeGreaterThan(1);
    expect(
      calls.every(([input]) => input.idempotencyKey === first.idempotencyKey),
    ).toBe(true);
    expect(api.createOralConsent).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByLabelText("分身名称"), {
      target: { value: "新版" },
    });
    await send();
    expect(calls.at(-1)?.[0].consentId).toBe("second");
    expect(calls.at(-1)?.[0].idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("声音克隆重试复用幂等键，标题变化后生成新键", async () => {
    currentPage = "person-voices";
    review = false;
    draft = { ipId: "p1", audioId: "voice-source" };
    api.createOralConsent
      .mockResolvedValueOnce({ id: "consent-1" })
      .mockResolvedValueOnce({ id: "consent-2" });
    api.createOralVoiceClone
      .mockRejectedValueOnce(new Error("network"))
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValue({ id: "voice-new", status: "RUNNING" });

    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    screen.getByRole("checkbox", { name: "确认声音克隆授权" }).click();
    const submit = screen.getByRole("button", { name: "开始克隆" });
    submit.click();
    await screen.findByRole("alert");
    submit.click();
    await vi.waitFor(() =>
      expect(api.createOralVoiceClone).toHaveBeenCalledTimes(2),
    );

    const firstKey = api.createOralVoiceClone.mock.calls[0]?.[0].idempotencyKey;
    const retryKey = api.createOralVoiceClone.mock.calls[1]?.[0].idempotencyKey;
    expect(firstKey).toEqual(expect.any(String));
    expect(retryKey).toBe(firstKey);
    expect(api.createOralConsent).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(submit).toBeEnabled());

    fireEvent.change(screen.getByLabelText("声音名称"), {
      target: { value: "测试人物本人音色 V2" },
    });
    submit.click();
    await vi.waitFor(() =>
      expect(api.createOralVoiceClone).toHaveBeenCalledTimes(3),
    );
    expect(api.createOralVoiceClone.mock.calls[2]?.[0].idempotencyKey).not.toBe(
      firstKey,
    );
  });

  it("shows a video compatibility stage after transfer and before completion", async () => {
    currentPage = "person-avatars";
    review = false;
    api.createMaterialUploadIntent.mockResolvedValue({
      asset_id: "compat-video",
    });
    api.uploadMaterial.mockResolvedValue(undefined);
    let finishCompletion!: (item: { asset_id: string }) => void;
    api.completeMaterialUpload.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishCompletion = resolve;
        }),
    );
    render(<PersonPage />);

    const create = screen
      .getAllByRole("button")
      .find((button) => button.textContent?.includes("MP4 / MOV"));
    expect(create).toBeDefined();
    fireEvent.click(create as HTMLButtonElement);
    const input = document.querySelector('input[type="file"]');
    expect(input).not.toBeNull();
    fireEvent.change(input as HTMLInputElement, {
      target: {
        files: [new File(["video"], "compat.mp4", { type: "video/mp4" })],
      },
    });

    expect(
      await screen.findByText("正在处理视频兼容版本…"),
    ).toBeInTheDocument();
    await act(async () => finishCompletion({ asset_id: "compat-video" }));
  });

  it("carries a scene photo into replacement without overwriting the original frame contract", () => {
    currentPage = "person-photos";
    render(<PersonPage />);
    screen.getByRole("button", { name: "用于人物置换" }).click();
    expect(patchDraft).toHaveBeenCalledWith({
      ipId: "p1",
      imageId: "scene",
    });
  });

  it("上传本地视频后提交视频分身", async () => {
    currentPage = "person-avatars";
    review = false;
    api.createMaterialUploadIntent.mockResolvedValue({
      asset_id: "video-asset",
      material_id: "asset:video-asset",
    });
    api.uploadMaterial.mockImplementation(
      (_intent: unknown, _file: File, onProgress: (value: number) => void) => {
        onProgress(45);
        return Promise.resolve();
      },
    );
    api.completeMaterialUpload.mockResolvedValue({ asset_id: "video-asset" });
    api.createOralConsent.mockResolvedValue({ id: "consent-video" });
    api.createOralAvatarClone.mockResolvedValue({
      id: "avatar-video",
      status: "RUNNING",
    });
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.change(screen.getByLabelText("选择人物视频"), {
      target: {
        files: [new File(["video"], "avatar.mp4", { type: "video/mp4" })],
      },
    });
    await screen.findByText("已上传：avatar.mp4");
    screen.getByRole("checkbox", { name: "确认分身克隆授权" }).click();
    screen.getByRole("button", { name: "开始制作视频分身" }).click();

    expect(api.putMaterial).toHaveBeenCalledWith(
      expect.objectContaining({ asset_id: "video-asset" }),
      expect.any(File),
      expect.any(Function),
      expect.any(AbortSignal),
      expect.any(Function),
    );
    await vi.waitFor(() =>
      expect(api.createOralAvatarClone).toHaveBeenCalledWith(
        expect.objectContaining({
          sourceAssetId: "video-asset",
          sourceKind: "VIDEO",
          consentId: "consent-video",
        }),
      ),
    );
  });

  it("上传本地 MP3 后提交声音克隆", async () => {
    currentPage = "person-voices";
    review = false;
    oralLive.uploadStudioMaterial.mockResolvedValue({
      id: "audio-asset",
      name: "voice.mp3",
      kind: "audio",
      group: "声音克隆样本",
      source: "我的上传",
      saved: true,
      allowedUses: ["voice_clone"],
    });
    api.createOralConsent.mockResolvedValue({ id: "consent-audio" });
    api.createOralVoiceClone.mockResolvedValue({
      id: "voice-new",
      status: "RUNNING",
    });
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [new File(["audio"], "voice.mp3", { type: "audio/mpeg" })],
      },
    });
    await screen.findByText("已上传：voice.mp3");
    screen.getByRole("checkbox", { name: "确认声音克隆授权" }).click();
    screen.getByRole("button", { name: "开始克隆" }).click();

    expect(oralLive.uploadStudioMaterial).toHaveBeenCalledWith(
      expect.any(File),
      {
        group: "声音克隆样本",
        audioPurpose: "voice_clone",
        durationSeconds: 30,
      },
      expect.any(Function),
      expect.any(AbortSignal),
    );
    await vi.waitFor(() =>
      expect(api.createOralVoiceClone).toHaveBeenCalledWith(
        expect.objectContaining({
          sourceAssetId: "audio-asset",
          consentId: "consent-audio",
        }),
      ),
    );
  });

  it("浏览器无法解码 WMA 时交给服务端检查音轨和时长", async () => {
    currentPage = "person-voices";
    review = false;
    oralLive.validateOralAudioFile.mockReturnValue(undefined);
    oralLive.readAudioDuration.mockRejectedValue(
      new Error("unsupported codec"),
    );
    render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "克隆新声音" }));
    const input = screen.getByLabelText("选择声音样本");
    expect(input).toHaveAttribute("accept", expect.stringContaining(".wmv"));
    fireEvent.change(input, {
      target: {
        files: [new File(["sample"], "voice.wma", { type: "audio/x-ms-wma" })],
      },
    });
    await screen.findByText("已上传：voice.wma");
    expect(oralLive.uploadStudioMaterial).toHaveBeenCalledWith(
      expect.any(File),
      {
        group: "声音克隆样本",
        audioPurpose: "voice_clone",
        durationSeconds: undefined,
      },
      expect.any(Function),
      expect.any(AbortSignal),
    );
  });

  it("取消声音样本上传后中止请求并忽略迟到完成", async () => {
    currentPage = "person-voices";
    review = false;
    let finishUpload!: (asset: {
      id: string;
      name: string;
      kind: "audio";
      group: string;
      source: string;
      saved: boolean;
      allowedUses: string[];
    }) => void;
    oralLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishUpload = resolve;
        }),
    );
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [new File(["ID3audio"], "voice.mp3", { type: "audio/mpeg" })],
      },
    });
    const cancel = await screen.findByRole("button", { name: "取消上传" });
    const signal = oralLive.uploadStudioMaterial.mock
      .calls[0][3] as AbortSignal;
    fireEvent.click(cancel);
    expect(signal.aborted).toBe(true);

    finishUpload({
      id: "late-voice-audio",
      name: "voice.mp3",
      kind: "audio",
      group: "声音克隆样本",
      source: "我的上传",
      saved: true,
      allowedUses: ["voice_clone"],
    });
    await Promise.resolve();

    expect(screen.queryByText("已上传：voice.mp3")).not.toBeInTheDocument();
    expect(api.createOralConsent).not.toHaveBeenCalled();
    expect(api.createOralVoiceClone).not.toHaveBeenCalled();
    expect(patchDraft).not.toHaveBeenCalled();
  });

  it("切换人物后忽略上一人物声音上传的迟到完成", async () => {
    currentPage = "person-voices";
    review = false;
    let finishUpload!: (asset: {
      id: string;
      name: string;
      kind: "audio";
      group: string;
      source: string;
      saved: boolean;
      allowedUses: string[];
    }) => void;
    oralLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishUpload = resolve;
        }),
    );
    const view = render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [new File(["ID3audio"], "old.mp3", { type: "audio/mpeg" })],
      },
    });
    await vi.waitFor(() =>
      expect(oralLive.uploadStudioMaterial).toHaveBeenCalledOnce(),
    );

    selectedPersonId = "p2";
    view.rerender(<PersonPage />);
    finishUpload({
      id: "old-person-audio",
      name: "old.mp3",
      kind: "audio",
      group: "声音克隆样本",
      source: "我的上传",
      saved: true,
      allowedUses: ["voice_clone"],
    });
    await Promise.resolve();

    expect(screen.queryByText("已上传：old.mp3")).not.toBeInTheDocument();
    expect(api.createOralConsent).not.toHaveBeenCalled();
    expect(api.createOralVoiceClone).not.toHaveBeenCalled();
  });

  it("离开声音页时中止上传并隔离迟到完成", async () => {
    currentPage = "person-voices";
    review = false;
    let finishUpload!: (asset: {
      id: string;
      name: string;
      kind: "audio";
      group: string;
      source: string;
      saved: boolean;
      allowedUses: string[];
    }) => void;
    oralLive.uploadStudioMaterial.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishUpload = resolve;
        }),
    );
    const view = render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [new File(["ID3audio"], "leave.mp3", { type: "audio/mpeg" })],
      },
    });
    await vi.waitFor(() =>
      expect(oralLive.uploadStudioMaterial).toHaveBeenCalledOnce(),
    );
    const signal = oralLive.uploadStudioMaterial.mock
      .calls[0][3] as AbortSignal;

    view.unmount();
    expect(signal.aborted).toBe(true);
    finishUpload({
      id: "unmounted-audio",
      name: "leave.mp3",
      kind: "audio",
      group: "声音克隆样本",
      source: "我的上传",
      saved: true,
      allowedUses: ["voice_clone"],
    });
    await Promise.resolve();

    expect(api.createOralConsent).not.toHaveBeenCalled();
    expect(api.createOralVoiceClone).not.toHaveBeenCalled();
    expect(patchDraft).not.toHaveBeenCalled();
  });

  it("未授权不能提交克隆，且上传格式错误可见", () => {
    currentPage = "person-voices";
    review = false;
    draft = { ipId: "p1", audioId: "voice-source" };
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    expect(screen.getByRole("button", { name: "开始克隆" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [
          new File(["bad"], "voice.exe", { type: "application/octet-stream" }),
        ],
      },
    });
    expect(screen.getByRole("alert")).toHaveTextContent("仅支持 MP3");
  });

  it("显示上传进度和服务端失败，并拒绝超大文件", async () => {
    currentPage = "person-avatars";
    review = false;
    let finishUpload: () => void = () => {};
    api.createMaterialUploadIntent.mockResolvedValue({
      asset_id: "video-asset",
      material_id: "asset:video-asset",
    });
    api.uploadMaterial.mockImplementation(
      (_intent: unknown, _file: File, onProgress: (value: number) => void) => {
        onProgress(45);
        return new Promise<void>((resolve) => {
          finishUpload = resolve;
        });
      },
    );
    api.completeMaterialUpload.mockRejectedValue(new Error("storage down"));
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.change(screen.getByLabelText("选择人物视频"), {
      target: {
        files: [new File(["video"], "avatar.mp4", { type: "video/mp4" })],
      },
    });
    expect(await screen.findByText("上传中 45%")).toBeInTheDocument();
    finishUpload();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "人物视频上传失败",
    );

    const tooLarge = new File(["video"], "large.mp4", { type: "video/mp4" });
    Object.defineProperty(tooLarge, "size", { value: 200 * 1024 * 1024 + 1 });
    fireEvent.change(screen.getByLabelText("选择人物视频"), {
      target: { files: [tooLarge] },
    });
    expect(screen.getByRole("alert")).toHaveTextContent("不能超过 200 MB");
  });

  it("审核示例模式不上传人物视频", () => {
    currentPage = "person-avatars";
    render(<PersonPage />);

    fireEvent.click(screen.getByRole("button", { name: "上传视频创建分身" }));
    fireEvent.click(screen.getByRole("button", { name: /上传你的真人视频/ }));

    expect(api.createMaterialUploadIntent).not.toHaveBeenCalled();
    expect(notify).toHaveBeenCalledWith("审核模式保留示例素材，不执行真实上传");
  });

  it("READY 声音可试听并通过后端确认使用", async () => {
    currentPage = "person-voices";
    review = false;
    api.confirmOralVoice.mockResolvedValue({
      id: "voice-pending",
      status: "READY",
      confirmed: true,
    });
    render(<PersonPage />);

    const card = screen.getByText("待确认音色").closest("article");
    expect(card).not.toBeNull();
    expect(
      within(card as HTMLElement).getByLabelText("待确认音色试听"),
    ).toHaveAttribute("src", "/voice-preview.mp3");
    within(card as HTMLElement)
      .getByRole("button", { name: "确认使用此声音" })
      .click();

    await vi.waitFor(() =>
      expect(api.confirmOralVoice).toHaveBeenCalledWith("voice-pending"),
    );
    expect(patchDraft).toHaveBeenCalledWith({
      ipId: "p1",
      voiceId: "voice-pending",
    });
  });

  it("READY 但试听样例未归档时不允许确认", () => {
    currentPage = "person-voices";
    review = false;
    render(<PersonPage />);

    const card = screen.getByText("待归档音色").closest("article");
    expect(card).not.toBeNull();
    expect(
      within(card as HTMLElement).getByText("试听样例归档中"),
    ).toBeInTheDocument();
    expect(
      within(card as HTMLElement).queryByRole("button", {
        name: "确认使用此声音",
      }),
    ).not.toBeInTheDocument();
  });

  it("声音样本明确限制为 5–180 秒 MP3 且不超过 20 MB", () => {
    currentPage = "person-voices";
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    expect(
      screen.getByText("5 秒到 3 分钟 · MP3/M4A/WAV 等常见音频 · 最大 20 MB"),
    ).toBeInTheDocument();
  });

  it("声音克隆超过供应商 20 MB 上限时不上传也不探测", async () => {
    currentPage = "person-voices";
    review = false;
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    const file = new File(["ID3audio"], "oversized.mp3", {
      type: "audio/mpeg",
    });
    Object.defineProperty(file, "size", { value: 20 * 1024 * 1024 + 1 });
    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: { files: [file] },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("20 MB");
    expect(oralLive.readAudioDuration).not.toHaveBeenCalled();
    expect(oralLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("声音样本选择使用独立用途选择器", () => {
    currentPage = "person-voices";
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "从素材选择声音样本" }));
    expect(openPicker).toHaveBeenCalledWith("voice-audio");
  });

  it("声音克隆样本超过 180 秒时在上传前拒绝", async () => {
    currentPage = "person-voices";
    review = false;
    oralLive.readAudioDuration.mockResolvedValue(181);
    render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );

    fireEvent.change(screen.getByLabelText("选择声音样本"), {
      target: {
        files: [new File(["ID3audio"], "too-long.mp3", { type: "audio/mpeg" })],
      },
    });

    expect(await screen.findByRole("alert")).toHaveTextContent("5–180 秒");
    expect(oralLive.uploadStudioMaterial).not.toHaveBeenCalled();
  });

  it("切换声音素材后清空旧授权状态", () => {
    currentPage = "person-voices";
    review = false;
    draft = { ipId: "p1", audioId: "voice-source" };
    const view = render(<PersonPage />);
    fireEvent.click(
      screen.getByRole("button", {
        name:
          currentPage === "person-avatars" ? "上传视频创建分身" : "克隆新声音",
      }),
    );
    const consent = screen.getByRole("checkbox", { name: "确认声音克隆授权" });
    consent.click();
    expect(consent).toBeChecked();

    draft = { ipId: "p1" };
    view.rerender(<PersonPage />);

    expect(consent).not.toBeChecked();
    expect(screen.getByRole("button", { name: "开始克隆" })).toBeDisabled();
  });

  it("正式模式自动刷新制作中分身，卸载后停止计时", async () => {
    vi.useFakeTimers();
    currentPage = "person-avatars";
    review = false;
    api.refreshOralAvatar.mockResolvedValue({ status: "RUNNING" });

    const view = render(<PersonPage />);
    await act(async () => vi.advanceTimersByTimeAsync(6_000));

    expect(api.refreshOralAvatar).toHaveBeenCalledWith("avatar-pending");
    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("正式模式自动刷新声音克隆和样例归档，错误可见", async () => {
    vi.useFakeTimers();
    currentPage = "person-voices";
    review = false;
    api.refreshOralVoice.mockRejectedValue(new Error("provider timeout"));

    const view = render(<PersonPage />);
    await act(async () => vi.advanceTimersByTimeAsync(6_000));

    expect(api.refreshOralVoice).toHaveBeenCalledWith("voice-running");
    expect(api.refreshOralVoice).toHaveBeenCalledWith("voice-archiving");
    expect(screen.getByRole("alert")).toHaveTextContent("声音状态自动刷新失败");
    view.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("声音结果只更新当前声音，原位显示试听并停止轮询", async () => {
    vi.useFakeTimers();
    currentPage = "person-voices";
    review = false;
    const next = {
      id: "voice-running",
      name: "克隆中音色",
      status: "READY",
      confirmed: false,
      url: "/ready.mp3",
    };
    api.refreshOralVoice.mockResolvedValue(next);
    oralLive.loadStudioVoice.mockResolvedValue(next);
    const initialData = voicePollingData();
    const view = render(<VoiceStateHarness initialData={initialData} />);
    const card = screen.getByText("克隆中音色").closest("article");
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    expect(refresh).not.toHaveBeenCalled();
    expect(screen.getByLabelText("克隆中音色试听")).toHaveAttribute(
      "src",
      "/ready.mp3",
    );
    expect(screen.getByText("克隆中音色").closest("article")).toBe(card);
    expect(studioDataOverride?.people[0].voices[1]).toBe(
      initialData.people[0].voices[1],
    );
    expect(studioDataOverride?.people[1]).toBe(initialData.people[1]);
    expect(studioDataOverride?.assets).toBe(initialData.assets);
    await act(async () => vi.advanceTimersByTimeAsync(12_000));
    expect(api.refreshOralVoice).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("声音手动刷新迟到结果不能覆盖自动轮询的新结果", async () => {
    vi.useFakeTimers();
    currentPage = "person-voices";
    review = false;
    let finishOld!: (value: unknown) => void;
    const next = {
      id: "voice-running",
      name: "克隆中音色",
      status: "READY",
      confirmed: false,
      url: "/ready.mp3",
    };
    api.refreshOralVoice
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishOld = resolve;
          }),
      )
      .mockResolvedValue(next);
    oralLive.loadStudioVoice.mockImplementation(
      async (record: unknown) => record,
    );
    const view = render(<VoiceStateHarness initialData={voicePollingData()} />);
    fireEvent.click(screen.getByRole("button", { name: "刷新克隆状态" }));
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    expect(screen.getByLabelText("克隆中音色试听")).toHaveAttribute(
      "src",
      "/ready.mp3",
    );
    await act(async () => {
      finishOld({ ...next, status: "RUNNING", url: undefined });
    });
    expect(screen.getByLabelText("克隆中音色试听")).toHaveAttribute(
      "src",
      "/ready.mp3",
    );
    expect(
      screen.queryByRole("button", { name: "刷新克隆状态" }),
    ).not.toBeInTheDocument();
    expect(refresh).not.toHaveBeenCalled();
    view.unmount();
  });

  it("审核模式不发起自动刷新", async () => {
    vi.useFakeTimers();
    currentPage = "person-voices";
    render(<PersonPage />);

    await act(async () => vi.advanceTimersByTimeAsync(12_000));

    expect(api.refreshOralVoice).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("审计员可继续分页读取人物和场景但不能新增人物", async () => {
    review = false;
    currentRole = "auditor";
    pagination = {
      people: { nextCursor: "next", total: 3 },
      scenes: { p1: { loaded: 1, total: 2 } },
    };
    live.loadMorePeople.mockResolvedValue({
      people: [],
      assets: [],
      errors: [],
      nextCursor: null,
      total: 3,
    });
    live.loadPersonAssets.mockResolvedValue({
      assets: [],
      errors: [],
      loaded: 2,
      total: 2,
    });
    const view = render(<PeoplePage />);

    expect(screen.getByText("测试人物")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新增人物" }));
    fireEvent.click(screen.getByRole("button", { name: "加载更多人物" }));
    expect(openLive).not.toHaveBeenCalled();
    expect(live.loadMorePeople).toHaveBeenCalledWith("next");

    view.unmount();
    currentPage = "person-photos";
    render(<PersonPage />);
    expect(screen.queryByRole("button", { name: "制作口播分身" })).toBeNull();
    expect(screen.getByRole("button", { name: "用于人物置换" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "加载更多场景" }));
    expect(live.loadPersonAssets).toHaveBeenCalledWith("p1", 1);
  });

  it("审计员的人物资料与口播克隆控件保持只读且不发 API", async () => {
    review = false;
    currentRole = "auditor";
    currentPage = "person-ip";
    const view = render(<PersonPage />);

    expect(screen.getByLabelText("姓名")).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "去文案工坊创作" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "保存 IP 定位" }));
    expect(api.updateSimpleCharacterProfile).not.toHaveBeenCalled();

    currentPage = "person-avatars";
    draft = { ipId: "p1", imageId: "scene" };
    view.rerender(<PersonPage />);
    expect(screen.getByRole("button", { name: "使用此分身" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "上传视频创建分身" }),
    ).toBeDisabled();

    currentPage = "person-voices";
    draft = { ipId: "p1", audioId: "voice-source" };
    view.rerender(<PersonPage />);
    expect(screen.getByRole("button", { name: "克隆新声音" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "确认使用此声音" }),
    ).toBeDisabled();

    expect(api.createOralConsent).not.toHaveBeenCalled();
    expect(api.createOralAvatarClone).not.toHaveBeenCalled();
    expect(api.createOralVoiceClone).not.toHaveBeenCalled();
    expect(api.confirmOralVoice).not.toHaveBeenCalled();
  });

  it("repairs a legacy preview once and refreshes the library", async () => {
    currentPage = "person-avatars";
    review = false;
    let finishRepair!: () => void;
    api.repairOralAvatarCompatibility.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          finishRepair = resolve;
        }),
    );
    render(<PersonPage />);

    const repair = screen.getByRole("button", { name: "修复预览" });
    fireEvent.click(repair);
    fireEvent.click(repair);
    expect(api.repairOralAvatarCompatibility).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("button", { name: "正在修复预览…" }),
    ).toBeDisabled();

    await act(async () => finishRepair());
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    expect(notify).toHaveBeenCalledWith("视频预览已修复");
    expect(screen.getByRole("button", { name: "修复预览" })).toBeEnabled();
  });

  it("keeps failed preview repair retryable and ignores a late response after leave", async () => {
    currentPage = "person-avatars";
    review = false;
    api.repairOralAvatarCompatibility.mockRejectedValue(
      new Error("repair failed"),
    );
    const view = render(<PersonPage />);
    const repair = screen.getByRole("button", { name: "修复预览" });
    fireEvent.click(repair);
    await waitFor(() =>
      expect(api.repairOralAvatarCompatibility).toHaveBeenCalledTimes(1),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "修复视频预览失败",
    );
    expect(repair).toBeEnabled();
    fireEvent.click(repair);
    await waitFor(() =>
      expect(api.repairOralAvatarCompatibility).toHaveBeenCalledTimes(2),
    );
    await waitFor(() => expect(repair).toBeEnabled());

    let finishRepair!: () => void;
    api.repairOralAvatarCompatibility.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishRepair = resolve;
        }),
    );
    const late = screen.getByRole("button", { name: "修复预览" });
    fireEvent.click(late);
    const beforeLeaveRefreshes = refresh.mock.calls.length;
    view.unmount();
    await act(async () => finishRepair());
    expect(refresh).toHaveBeenCalledTimes(beforeLeaveRefreshes);
  });

  it("does not silently switch to another person when the selected id is stale", () => {
    currentPage = "person-ip";
    selectedPersonId = "missing-person";
    render(<PersonPage />);
    expect(screen.getByText("未选择人物")).toBeInTheDocument();
    expect(screen.queryByText("测试人物")).not.toBeInTheDocument();
  });
  it.each(["cancel", "person", "unmount"])(
    "视频上传 %s 后中止并忽略迟到完成",
    async (action) => {
      currentPage = "person-avatars";
      review = false;
      api.createMaterialUploadIntent.mockResolvedValue({
        asset_id: "video-late",
      });
      let finish!: (item: { asset_id: string }) => void;
      api.putMaterial.mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      const view = render(<PersonPage />);
      fireEvent.click(screen.getByRole("button", { name: "上传视频创建分身" }));
      fireEvent.change(screen.getByLabelText("选择人物视频"), {
        target: {
          files: [new File(["video"], "late.mp4", { type: "video/mp4" })],
        },
      });
      await waitFor(() => expect(api.putMaterial).toHaveBeenCalledTimes(1));
      const signal = api.putMaterial.mock.calls[0][3] as AbortSignal;
      if (action === "cancel")
        fireEvent.click(screen.getByRole("button", { name: "取消上传" }));
      else if (action === "person") {
        selectedPersonId = "p2";
        view.rerender(<PersonPage />);
      } else view.unmount();
      expect(signal.aborted).toBe(true);
      await act(async () => finish({ asset_id: "late-video" }));
      expect(screen.queryByText("已上传：late.mp4")).toBeNull();
      expect(api.createOralAvatarClone).not.toHaveBeenCalled();
    },
  );

  it("离开人物后迟到的视频授权不继续提交克隆", async () => {
    currentPage = "person-avatars";
    review = false;
    api.createMaterialUploadIntent.mockResolvedValue({ asset_id: "video" });
    api.putMaterial.mockResolvedValue({ asset_id: "video" });
    let finishConsent!: (value: { id: string }) => void;
    api.createOralConsent.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishConsent = resolve;
        }),
    );
    const view = render(<PersonPage />);
    fireEvent.click(screen.getByRole("button", { name: "上传视频创建分身" }));
    fireEvent.change(screen.getByLabelText("选择人物视频"), {
      target: {
        files: [new File(["video"], "own.mp4", { type: "video/mp4" })],
      },
    });
    await screen.findByText("已上传：own.mp4");
    fireEvent.click(screen.getByLabelText("确认分身克隆授权"));
    fireEvent.click(screen.getByRole("button", { name: "开始制作视频分身" }));
    await waitFor(() => expect(api.createOralConsent).toHaveBeenCalled());
    selectedPersonId = "p2";
    view.rerender(<PersonPage />);
    await act(async () => finishConsent({ id: "late-consent" }));
    expect(api.createOralAvatarClone).not.toHaveBeenCalled();
  });

  it("口播分身卡片直接播放，不再提供下载", () => {
    currentPage = "person-avatars";
    review = false;
    render(<PersonPage />);
    const card = screen.getByText("测试分身").closest("article");
    expect(
      within(card as HTMLElement).queryByRole("button", { name: /下载/ }),
    ).toBeNull();
    expect(
      within(card as HTMLElement).getByRole("button", { name: "使用此分身" }),
    ).toBeEnabled();
  });

  it("删除口播分身需二次确认并在正式模式调用后端", async () => {
    currentPage = "person-avatars";
    review = false;
    api.deleteOralAvatar.mockResolvedValue({
      id: "avatar-1",
      deleted_at: "2026-09-19T10:00:00+00:00",
    });
    render(<PersonPage />);
    const card = screen.getByText("测试分身").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    expect(
      await screen.findByText(/确定删除「测试分身」吗/),
    ).toBeInTheDocument();
    expect(api.deleteOralAvatar).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() =>
      expect(api.deleteOralAvatar).toHaveBeenCalledWith("avatar-1"),
    );
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(notify).toHaveBeenCalledWith("口播分身已删除");
  });

  it("审核模式删除口播分身只本地移除不调用后端", async () => {
    currentPage = "person-avatars";
    review = true;
    render(<PersonPage />);
    const card = screen.getByText("测试分身").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(updateData).toHaveBeenCalled());
    expect(api.deleteOralAvatar).not.toHaveBeenCalled();
    expect(notify).toHaveBeenCalledWith("口播分身已删除");
  });

  it("声音卡片直接试听，不再提供下载", () => {
    currentPage = "person-voices";
    review = false;
    render(<PersonPage />);
    const card = screen.getByText("待确认音色").closest("article");
    expect(
      within(card as HTMLElement).getByLabelText("待确认音色试听"),
    ).toHaveAttribute("src", "/voice-preview.mp3");
    expect(
      within(card as HTMLElement).queryByRole("button", { name: /下载/ }),
    ).toBeNull();
  });

  it("删除声音需二次确认并在正式模式调用后端", async () => {
    currentPage = "person-voices";
    review = false;
    api.deleteOralVoice.mockResolvedValue({
      id: "voice-pending",
      deleted_at: "2026-09-19T10:00:00+00:00",
    });
    render(<PersonPage />);
    const card = screen.getByText("待确认音色").closest("article");
    fireEvent.click(
      within(card as HTMLElement).getByRole("button", { name: "删除" }),
    );
    expect(
      await screen.findByText(/确定删除「待确认音色」吗/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() =>
      expect(api.deleteOralVoice).toHaveBeenCalledWith("voice-pending"),
    );
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(notify).toHaveBeenCalledWith("声音已删除");
  });

  it("制作中的声音不提供删除入口", () => {
    currentPage = "person-voices";
    review = false;
    render(<PersonPage />);
    const card = screen.getByText("克隆中音色").closest("article");
    expect(
      within(card as HTMLElement).queryByRole("button", { name: "删除" }),
    ).toBeNull();
  });

  it("审计员只能查看：使用、改名与删除都禁用", () => {
    currentRole = "auditor";
    review = false;
    currentPage = "person-avatars";
    render(<PersonPage />);
    const card = screen.getByText("测试分身").closest("article");
    for (const name of ["使用此分身", "修改测试分身的名称", "删除"]) {
      expect(
        within(card as HTMLElement).getByRole("button", { name }),
      ).toBeDisabled();
    }
  });
});
