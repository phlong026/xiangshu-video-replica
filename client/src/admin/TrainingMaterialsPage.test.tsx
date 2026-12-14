import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setAdminCsrfToken } from "../api";
import { TrainingMaterialsPage } from "./TrainingMaterialsPage";

afterEach(() => vi.unstubAllGlobals());
beforeEach(() => setAdminCsrfToken("csrf-token-1"));

const LIST_PAYLOAD = {
  items: [
    {
      id: "tm-1",
      title: "三步完成爆款复刻",
      description: "新手必看的完整流程演示",
      kind: "video",
      kind_label: "视频",
      content_type: "video/mp4",
      file_suffix: ".mp4",
      size_bytes: 12 * 1024 * 1024,
      tags: ["入门教程", "剪映"],
      sort_order: 10,
      visible: true,
      download_count: 7,
      has_cover: true,
      created_by: "honor",
      created_at: "2026-11-01T02:00:00Z",
      updated_at: "2026-11-01T02:00:00Z",
    },
    {
      id: "tm-2",
      title: "结算规则讲义",
      description: "",
      kind: "doc",
      kind_label: "文档",
      content_type: "application/pdf",
      file_suffix: ".pdf",
      size_bytes: 300 * 1024,
      tags: ["结算"],
      sort_order: 5,
      visible: false,
      download_count: 0,
      has_cover: false,
      created_by: "honor",
      created_at: "2026-11-01T01:00:00Z",
      updated_at: "2026-11-01T01:00:00Z",
    },
  ],
  tag_facet: ["入门教程", "剪映", "结算"],
  total: 2,
  limit: 20,
  offset: 0,
};

function stubFetch(
  overrides: {
    writes?: Array<{ url: string; method: string; body?: unknown }>;
    list?: object;
  } = {},
) {
  const writes = overrides.writes ?? [];
  return vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (String(url).includes("/training-materials/cover-urls")) {
      return { ok: true, status: 200, json: async () => ({ urls: {} }) };
    }
    if (
      String(url).includes("/api/control/training-materials") &&
      method === "GET" &&
      !String(url).includes("/direct-link")
    ) {
      return {
        ok: true,
        status: 200,
        json: async () => overrides.list ?? LIST_PAYLOAD,
      };
    }
    writes.push({ url: String(url), method, body: init?.body });
    if (String(url).includes("/direct-link")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          url: "https://cdn.example.invalid/d/1/2/a.mp4?auth_key=abc",
          expires_at: String(Math.floor(Date.now() / 1000) + 1800),
          title: "三步完成爆款复刻",
          file_suffix: ".mp4",
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ id: "tm-new" }) };
  });
}

type UploadRequestStub = {
  withCredentials: boolean;
  timeout: number;
  status: number;
  responseText: string;
  upload: { onprogress: ((event: ProgressEvent) => void) | null };
  onload: (() => void) | null;
  onerror: (() => void) | null;
  ontimeout: (() => void) | null;
  onabort: (() => void) | null;
  open: ReturnType<typeof vi.fn>;
  setRequestHeader: ReturnType<typeof vi.fn>;
  send: ReturnType<typeof vi.fn>;
};

function stubUploadRequests(): UploadRequestStub[] {
  const requests: UploadRequestStub[] = [];
  vi.stubGlobal(
    "XMLHttpRequest",
    // biome-ignore lint/complexity/useArrowFunction: XMLHttpRequest 替身必须可构造。
    vi.fn(function () {
      const request: UploadRequestStub = {
        withCredentials: false,
        timeout: 0,
        status: 201,
        responseText: JSON.stringify({ id: "tm-new" }),
        upload: { onprogress: null },
        onload: null,
        onerror: null,
        ontimeout: null,
        onabort: null,
        open: vi.fn(),
        setRequestHeader: vi.fn(),
        send: vi.fn(),
      };
      requests.push(request);
      return request;
    }),
  );
  return requests;
}

async function openUploadDialog() {
  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "上传素材" }));
}

function validVideo(name = "教程.mp4") {
  return new File(["video"], name, { type: "video/mp4" });
}

function fillRequiredUploadFields() {
  fireEvent.change(screen.getByLabelText("标签"), {
    target: { value: "入门教程" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "操作原因" }), {
    target: { value: "新增培训资料" },
  });
}

it("封面对象缺失时本页只请求一次签名，保留素材列表", async () => {
  const fetchMock = stubFetch();
  vi.stubGlobal("fetch", fetchMock);
  render(<TrainingMaterialsPage />);
  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  await waitFor(() =>
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/cover-urls")),
    ).toBe(true),
  );
  expect(
    fetchMock.mock.calls.filter(([url]) => String(url).includes("/cover-urls")),
  ).toHaveLength(1);
});

it("培训素材页：渲染清单与上下架状态，下架走确认原因提交", async () => {
  const fetchMock = stubFetch({ writes: [] });
  vi.stubGlobal("fetch", fetchMock);
  render(<TrainingMaterialsPage />);

  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  expect(screen.getByText("结算规则讲义")).toBeInTheDocument();
  // 「视频」同时出现在格式分组 tab 与素材类型列，按多重匹配断言。
  expect(screen.getAllByText("视频").length).toBeGreaterThan(1);
  // 「上架」同时出现在状态徽章与操作按钮上，按多重匹配断言。
  expect(screen.getAllByText("上架").length).toBe(2);
  expect(screen.getByText("已下架")).toBeInTheDocument();
  expect(screen.getByText(/12\.00 MB/)).toBeInTheDocument();
  expect(screen.getByText(/300\.0 KB/)).toBeInTheDocument();
  // 卡片视图：封面状态徽标、历史签发计数与排序并入信息行。
  expect(screen.getByText("已生成封面")).toBeInTheDocument();
  expect(screen.getByText("无封面")).toBeInTheDocument();
  expect(screen.getByText(/历史签发下载链接 7 次/)).toBeInTheDocument();
  expect(screen.getByText(/排序 10/)).toBeInTheDocument();
  // 卡片标签逐枚渲染 + 筛选 chips（分页前聚合面）。
  expect(screen.getAllByText("#入门教程").length).toBeGreaterThan(1);
  expect(screen.getAllByText("#剪映").length).toBeGreaterThan(1);
  expect(screen.getByRole("button", { name: "#结算" })).toBeInTheDocument();

  // 下架是固定原因的即时开关（与公告置顶同款），直接发 PATCH visible:false。
  fireEvent.click(screen.getAllByRole("button", { name: "下架" })[0]);
  await waitFor(() => {
    const patch = fetchMock.mock.calls.find(
      ([url, init]) =>
        String(url).includes("/training-materials/tm-1") &&
        (init?.method ?? "GET") === "PATCH",
    );
    expect(patch).toBeTruthy();
    const body = JSON.parse(String((patch?.[1] as RequestInit)?.body));
    expect(body.visible).toBe(false);
    expect(body.confirm).toBe(true);
  });

  // 删除走 reason 弹窗（写契约）。
  fireEvent.click(screen.getAllByRole("button", { name: "删除" })[0]);
  fireEvent.change(screen.getByLabelText(/操作原因/), {
    target: { value: "内容过期清理" },
  });
  fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
  await waitFor(() => {
    const remove = fetchMock.mock.calls.find(
      ([url, init]) =>
        String(url).includes("/training-materials/tm-1") &&
        (init?.method ?? "GET") === "DELETE",
    );
    expect(remove).toBeTruthy();
  });
});

it("培训素材页：上传弹窗可通过文件选择器选取文件并自动生成标题", async () => {
  const fetchMock = stubFetch();
  vi.stubGlobal("fetch", fetchMock);
  render(<TrainingMaterialsPage />);

  await openUploadDialog();

  const file = validVideo();
  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [file] },
  });
  expect(screen.getByLabelText("标题")).toHaveValue("教程");
  expect(screen.getByText(/文件校验通过/)).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "上传并上架" }),
  ).toBeInTheDocument();
});

it("培训素材页：拖拽单个文件进入上传区时选中该文件", async () => {
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.drop(
    screen.getByRole("button", { name: /拖拽文件到这里.*选择文件/ }),
    {
      dataTransfer: { files: [validVideo("拖拽课程.mp4")] },
    },
  );
  expect(screen.getByLabelText("标题")).toHaveValue("拖拽课程");
  expect(screen.getByText(/拖拽课程\.mp4/)).toBeInTheDocument();
});

it("培训素材页：替换文件时保留运营手工填写的标题", async () => {
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  const fileInput = screen.getByLabelText("选择文件");
  fireEvent.change(fileInput, { target: { files: [validVideo()] } });
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "手工课程标题" },
  });
  fireEvent.change(fileInput, {
    target: { files: [validVideo("替换文件.mp4")] },
  });
  expect(screen.getByLabelText("标题")).toHaveValue("手工课程标题");
});

it("培训素材页：白名单外文件提示拒绝且不创建上传请求", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: {
      files: [new File(["mz"], "a.exe", { type: "application/octet-stream" })],
    },
  });
  expect(screen.getByText(/仅支持视频/)).toBeInTheDocument();
  expect(requests).toHaveLength(0);
});

it("培训素材页：未填写标签时在提交前拦截", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "操作原因" }), {
    target: { value: "上架" },
  });
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  expect(
    (await screen.findAllByText(/请至少填写 1 个标签/)).length,
  ).toBeGreaterThan(0);
  expect(requests).toHaveLength(0);
});

it("培训素材页：取消立即上架时动作明确显示为上传草稿", async () => {
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.click(screen.getByRole("checkbox", { name: "立即上架" }));
  expect(
    screen.getByRole("button", { name: "上传为草稿" }),
  ).toBeInTheDocument();
});

it("培训素材页：上传草稿提交完整表单字段", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  const file = validVideo();
  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [file] },
  });
  fireEvent.change(screen.getByLabelText("标题"), {
    target: { value: "进阶培训" },
  });
  fireEvent.change(screen.getByLabelText("标签"), {
    target: { value: "进阶、剪辑" },
  });
  fireEvent.click(screen.getByText("说明与排序"));
  fireEvent.change(screen.getByLabelText("说明"), {
    target: { value: "内部校对后再上架" },
  });
  fireEvent.change(screen.getByRole("spinbutton", { name: "排序权重" }), {
    target: { value: "12" },
  });
  fireEvent.click(screen.getByRole("checkbox", { name: "立即上架" }));
  fireEvent.change(screen.getByRole("textbox", { name: "操作原因" }), {
    target: { value: "先保存草稿" },
  });
  fireEvent.click(screen.getByRole("button", { name: "上传为草稿" }));

  expect(requests).toHaveLength(1);
  const form = requests[0].send.mock.calls[0][0] as FormData;
  expect(form.get("file")).toEqual(
    expect.objectContaining({ name: "教程.mp4", type: "video/mp4", size: 5 }),
  );
  expect(form.get("title")).toBe("进阶培训");
  expect(form.get("description")).toBe("内部校对后再上架");
  expect(form.get("tags")).toBe('["进阶","剪辑"]');
  expect(form.get("sort_order")).toBe("12");
  expect(form.get("visible")).toBe("false");
  expect(form.get("confirm")).toBe("true");
  expect(form.get("reason")).toBe("先保存草稿");
});

it.each([
  ["1.5", "排序权重必须为整数。"],
  ["2147483648", "排序权重超出可保存的范围。"],
])(
  "培训素材页：无效排序 %s 在提交前重新展开选填区并聚焦提示",
  async (value, message) => {
    const requests = stubUploadRequests();
    vi.stubGlobal("fetch", stubFetch());
    render(<TrainingMaterialsPage />);
    await openUploadDialog();

    fireEvent.change(screen.getByLabelText("选择文件"), {
      target: { files: [validVideo()] },
    });
    fillRequiredUploadFields();
    const summary = screen.getByText("说明与排序");
    fireEvent.click(summary);
    const sortOrder = screen.getByRole("spinbutton", { name: "排序权重" });
    fireEvent.change(sortOrder, { target: { value } });
    fireEvent.click(summary);
    expect(summary.closest("details")).not.toHaveAttribute("open");

    fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(summary.closest("details")).toHaveAttribute("open");
    expect(sortOrder).toHaveFocus();
    expect(requests).toHaveLength(0);
  },
);

it("培训素材页：标签包含服务端不支持字符时在提交前拦截", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fireEvent.change(screen.getByLabelText("标签"), {
    target: { value: "入门😀" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "操作原因" }), {
    target: { value: "新增培训资料" },
  });
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));

  expect(await screen.findByText("标签含不支持的字符。")).toBeInTheDocument();
  expect(screen.getByLabelText("标签")).toHaveFocus();
  expect(requests).toHaveLength(0);
});

it("培训素材页：2 GiB 文件通过校验，超过 1 字节立即拒绝", async () => {
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);

  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "上传素材" }));
  const input = screen.getByLabelText("选择文件");
  const atLimit = new File(["x"], "课程.mp4", { type: "video/mp4" });
  Object.defineProperty(atLimit, "size", { value: 2 * 1024 * 1024 * 1024 });

  fireEvent.change(input, { target: { files: [atLimit] } });
  expect(screen.getByText(/文件校验通过/)).toBeInTheDocument();

  const overLimit = new File(["x"], "超限.mp4", { type: "video/mp4" });
  Object.defineProperty(overLimit, "size", {
    value: 2 * 1024 * 1024 * 1024 + 1,
  });
  fireEvent.change(input, { target: { files: [overLimit] } });
  expect(screen.getByText(/文件超过 2 GiB 上限/)).toBeInTheDocument();
});

it("培训素材页：上传中显示百分比并锁定替换文件和关闭弹窗", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fillRequiredUploadFields();
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  expect(requests).toHaveLength(1);
  requests[0].upload.onprogress?.({
    lengthComputable: true,
    loaded: 42,
    total: 100,
  } as ProgressEvent);

  expect(await screen.findByText("42%")).toBeInTheDocument();
  expect(screen.getByLabelText("选择文件")).toBeDisabled();
  expect(screen.getByRole("button", { name: "取消" })).toBeDisabled();
  fireEvent.keyDown(window, { key: "Escape" });
  expect(
    screen.getByRole("dialog", { name: "上传培训素材" }),
  ).toBeInTheDocument();
});

it("培训素材页：请求体上传完成后显示正在保存而不假装已完成", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fillRequiredUploadFields();
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  requests[0].upload.onprogress?.({
    lengthComputable: true,
    loaded: 100,
    total: 100,
  } as ProgressEvent);

  expect(await screen.findByRole("status")).toHaveTextContent("正在保存素材");
  expect(screen.queryByText("上传完成")).not.toBeInTheDocument();
});

it("培训素材页：99.8% 的请求体进度不会提前显示正在保存", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fillRequiredUploadFields();
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  requests[0].upload.onprogress?.({
    lengthComputable: true,
    loaded: 998,
    total: 1000,
  } as ProgressEvent);

  expect(await screen.findByText("99%")).toBeInTheDocument();
  expect(screen.getByRole("status")).not.toHaveTextContent("正在保存素材");
});

it("培训素材页：网络失败后保留表单并沿用幂等键重新上传", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fillRequiredUploadFields();
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  requests[0].onerror?.();
  expect(await screen.findByRole("button", { name: "重新上传" })).toBeEnabled();
  expect(screen.getByLabelText("标题")).toHaveValue("教程");
  fireEvent.click(screen.getByRole("button", { name: "重新上传" }));

  expect(requests).toHaveLength(2);
  const firstKey = requests[0].setRequestHeader.mock.calls.find(
    ([name]) => String(name).toLowerCase() === "idempotency-key",
  )?.[1];
  const retryKey = requests[1].setRequestHeader.mock.calls.find(
    ([name]) => String(name).toLowerCase() === "idempotency-key",
  )?.[1];
  expect(retryKey).toBe(firstKey);
});

it("培训素材页：改为草稿后再恢复上架会复用原上架提交的键", async () => {
  const requests = stubUploadRequests();
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage />);
  await openUploadDialog();

  fireEvent.change(screen.getByLabelText("选择文件"), {
    target: { files: [validVideo()] },
  });
  fillRequiredUploadFields();

  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));
  requests[0].onerror?.();
  await screen.findByRole("button", { name: "重新上传" });

  fireEvent.click(screen.getByRole("checkbox", { name: "立即上架" }));
  fireEvent.click(screen.getByRole("button", { name: "上传为草稿" }));
  requests[1].onerror?.();
  await screen.findByRole("button", { name: "重新上传" });

  fireEvent.click(screen.getByRole("checkbox", { name: "立即上架" }));
  fireEvent.click(screen.getByRole("button", { name: "上传并上架" }));

  expect(requests).toHaveLength(3);
  const visibility = requests.map((request) =>
    (request.send.mock.calls[0][0] as FormData).get("visible"),
  );
  expect(visibility).toEqual(["true", "false", "true"]);
  const keys = requests.map(
    (request) =>
      request.setRequestHeader.mock.calls.find(
        ([name]) => String(name).toLowerCase() === "idempotency-key",
      )?.[1],
  );
  expect(keys[0]).toEqual(expect.any(String));
  expect(keys[1]).toEqual(expect.any(String));
  expect(keys[1]).not.toBe(keys[0]);
  expect(keys[2]).toBe(keys[0]);
});

it("培训素材页：复制直链写剪贴板并提示时效", async () => {
  const fetchMock = stubFetch();
  vi.stubGlobal("fetch", fetchMock);
  const writeText = vi.fn(async () => undefined);
  Object.assign(navigator, { clipboard: { writeText } });
  render(<TrainingMaterialsPage />);

  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  fireEvent.click(screen.getAllByRole("button", { name: "复制直链" })[0]);
  await waitFor(() => {
    expect(writeText).toHaveBeenCalledWith(
      expect.stringContaining("auth_key=abc"),
    );
  });
  expect(await screen.findByText(/直链已复制/)).toBeInTheDocument();
});

it("培训素材页：readOnly 时只读无操作按钮", async () => {
  vi.stubGlobal("fetch", stubFetch());
  render(<TrainingMaterialsPage readOnly />);
  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "上传素材" })).toBeNull();
  expect(screen.queryByRole("button", { name: "下架" })).toBeNull();
  expect(screen.queryByRole("button", { name: "复制直链" })).toBeNull();
});
