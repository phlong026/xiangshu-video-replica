import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
      tags: ["入门教程", "剪映"],
      sort_order: 10,
      visible: true,
      external_url: "https://example.com/replica",
      folder_id: "folder-1",
      download_count: 7,
      created_by: "honor",
      created_at: "2026-11-01T02:00:00Z",
      updated_at: "2026-11-01T02:00:00Z",
    },
    {
      id: "tm-legacy",
      title: "存量待补网址",
      description: "",
      tags: ["结算"],
      sort_order: 5,
      visible: false,
      external_url: "",
      folder_id: "",
      download_count: 0,
      created_by: "honor",
      created_at: "2026-11-01T01:00:00Z",
      updated_at: "2026-11-01T01:00:00Z",
    },
  ],
  folders: [
    {
      id: "folder-1",
      title: "入门课程",
      parent_id: "",
      sort_order: 10,
      material_count: 1,
    },
    {
      id: "folder-2",
      title: "第一章",
      parent_id: "folder-1",
      sort_order: 0,
      material_count: 0,
    },
  ],
  tag_facet: ["入门教程", "剪映", "结算"],
  total: 2,
  limit: 20,
  offset: 0,
};

type WriteCall = { url: string; method: string; body: Record<string, unknown> };

function stubFetch(list: object = LIST_PAYLOAD) {
  const writes: WriteCall[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (method === "GET") {
      return {
        ok: true,
        status: 200,
        json: async () => list,
      };
    }
    writes.push({
      url: String(url),
      method,
      body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
    });
    return {
      ok: true,
      status: 200,
      json: async () => ({ id: "new-id", deleted: true }),
    };
  });
  vi.stubGlobal("fetch", fetchMock);
  return writes;
}

it("展示素材清单与多级文件夹，待补网址的存量素材有明确标记", async () => {
  stubFetch();
  render(<TrainingMaterialsPage />);
  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  expect(screen.getByText("存量待补网址")).toBeInTheDocument();
  expect(screen.getByText("https://example.com/replica")).toBeInTheDocument();
  expect(screen.getByText("待补网址")).toBeInTheDocument();
  const folderPanel = screen.getByLabelText("素材文件夹");
  expect(within(folderPanel).getByText("入门课程")).toBeInTheDocument();
  expect(within(folderPanel).getByText("第一章")).toBeInTheDocument();
  expect(within(folderPanel).getByText("1 个素材")).toBeInTheDocument();
  // 筛选下拉包含全部、未分类与全部文件夹。
  const filter = screen.getByLabelText("按文件夹筛选");
  expect(
    within(filter).getByRole("option", { name: "全部素材" }),
  ).toBeInTheDocument();
  expect(
    within(filter).getByRole("option", { name: "未分类" }),
  ).toBeInTheDocument();
  expect(
    within(filter).getByRole("option", { name: "— 第一章" }),
  ).toBeInTheDocument();
});

it("新增外链素材提交 JSON 写契约，不产生上传请求", async () => {
  const writes = stubFetch();
  render(<TrainingMaterialsPage />);
  fireEvent.click(await screen.findByRole("button", { name: "新增素材" }));
  const dialog = await screen.findByRole("dialog", { name: "新增培训素材" });
  fireEvent.change(within(dialog).getByLabelText("标题"), {
    target: { value: "外链新素材" },
  });
  fireEvent.change(within(dialog).getByLabelText("跳转网址"), {
    target: { value: " https://example.com/course " },
  });
  fireEvent.change(within(dialog).getByLabelText("所属文件夹"), {
    target: { value: "folder-2" },
  });
  fireEvent.change(
    within(dialog).getByLabelText("标签（必填 1-5 个，逗号/顿号分隔）"),
    { target: { value: "入门教程、剪映" } },
  );
  fireEvent.change(within(dialog).getByLabelText("说明"), {
    target: { value: "完整教程" },
  });
  fireEvent.change(within(dialog).getByLabelText("操作原因"), {
    target: { value: "录入外链素材" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "保存素材" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].method).toBe("POST");
  expect(new URL(writes[0].url, "http://localhost").pathname).toBe(
    "/api/control/training-materials",
  );
  expect(writes[0].body).toMatchObject({
    title: "外链新素材",
    description: "完整教程",
    tags: ["入门教程", "剪映"],
    external_url: "https://example.com/course",
    folder_id: "folder-2",
    sort_order: 0,
    visible: true,
    confirm: true,
    reason: "录入外链素材",
  });
  expect(
    await screen.findByText("「外链新素材」已新增并上架。"),
  ).toBeInTheDocument();
});

it("新增素材缺网址时在弹窗内拦截，不发起写请求", async () => {
  const writes = stubFetch();
  render(<TrainingMaterialsPage />);
  fireEvent.click(await screen.findByRole("button", { name: "新增素材" }));
  const dialog = await screen.findByRole("dialog", { name: "新增培训素材" });
  fireEvent.change(within(dialog).getByLabelText("标题"), {
    target: { value: "缺网址" },
  });
  fireEvent.change(
    within(dialog).getByLabelText("标签（必填 1-5 个，逗号/顿号分隔）"),
    { target: { value: "入门" } },
  );
  fireEvent.change(within(dialog).getByLabelText("操作原因"), {
    target: { value: "测试校验" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "保存素材" }));
  expect(await within(dialog).findByRole("alert")).toHaveTextContent(
    "请填写跳转网址。",
  );
  expect(writes).toHaveLength(0);
});

it("编辑存量待补网址素材时补填网址并重新上架", async () => {
  const writes = stubFetch();
  render(<TrainingMaterialsPage />);
  const card = (await screen.findByText("存量待补网址")).closest("article");
  expect(card).not.toBeNull();
  fireEvent.click(
    within(card as HTMLElement).getByRole("button", { name: "编辑" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "编辑培训素材" });
  fireEvent.change(within(dialog).getByLabelText("跳转网址"), {
    target: { value: "https://example.com/legacy" },
  });
  fireEvent.click(within(dialog).getByLabelText(/立即上架/));
  fireEvent.change(within(dialog).getByLabelText("操作原因"), {
    target: { value: "补齐跳转网址并上架" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "保存修改" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].method).toBe("PATCH");
  expect(writes[0].body).toMatchObject({
    external_url: "https://example.com/legacy",
    folder_id: null,
    visible: true,
    reason: "补齐跳转网址并上架",
  });
});

it("新建与删除文件夹走文件夹端点，删除前提示内容上移一级", async () => {
  const writes = stubFetch();
  render(<TrainingMaterialsPage />);
  fireEvent.click(await screen.findByRole("button", { name: "新建文件夹" }));
  const createDialog = await screen.findByRole("dialog", {
    name: "新建文件夹",
  });
  fireEvent.change(within(createDialog).getByLabelText("文件夹名称"), {
    target: { value: "进阶课程" },
  });
  fireEvent.change(within(createDialog).getByLabelText("排序权重"), {
    target: { value: "3" },
  });
  fireEvent.change(within(createDialog).getByLabelText("操作原因"), {
    target: { value: "分类整理" },
  });
  fireEvent.click(
    within(createDialog).getByRole("button", { name: "创建文件夹" }),
  );
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].method).toBe("POST");
  expect(new URL(writes[0].url, "http://localhost").pathname).toBe(
    "/api/control/training-materials/folders",
  );
  expect(writes[0].body).toMatchObject({
    title: "进阶课程",
    parent_id: null,
    sort_order: 3,
  });

  const folderRow = within(await screen.findByLabelText("素材文件夹"))
    .getByText("入门课程")
    .closest("li");
  expect(folderRow).not.toBeNull();
  fireEvent.click(
    within(folderRow as HTMLElement).getByRole("button", { name: "删除" }),
  );
  const deleteDialog = await screen.findByRole("dialog", {
    name: "删除文件夹",
  });
  expect(deleteDialog).toHaveTextContent("不会删除素材");
  fireEvent.change(within(deleteDialog).getByLabelText("操作原因"), {
    target: { value: "调整目录结构" },
  });
  fireEvent.click(
    within(deleteDialog).getByRole("button", { name: "确认删除" }),
  );
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1].method).toBe("DELETE");
  expect(new URL(writes[1].url, "http://localhost").pathname).toBe(
    "/api/control/training-materials/folders/folder-1",
  );
});

it("只读管理员看不到素材与文件夹的写操作入口", async () => {
  stubFetch();
  render(<TrainingMaterialsPage readOnly />);
  expect(await screen.findByText("三步完成爆款复刻")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "新增素材" })).toBeNull();
  expect(screen.queryByRole("button", { name: "新建文件夹" })).toBeNull();
  expect(screen.queryByRole("button", { name: "编辑" })).toBeNull();
  expect(screen.queryByRole("button", { name: "删除" })).toBeNull();
});
