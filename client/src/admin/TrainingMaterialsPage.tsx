import { useCallback, useEffect, useMemo, useState } from "react";
import {
  createTrainingMaterial,
  createTrainingMaterialFolder,
  deleteTrainingMaterial,
  deleteTrainingMaterialFolder,
  listTrainingMaterials,
  type TrainingMaterialFolder,
  type TrainingMaterialItem,
  updateTrainingMaterial,
  updateTrainingMaterialFolder,
} from "../api.admin";
import {
  parseTagInput,
  trainingTagError,
  trainingUrlError,
} from "./trainingMaterialForm";
import { ConfirmDialog } from "./ui/ConfirmDialog";
import { ListPage } from "./ui/ListPage";
import { Pagination } from "./ui/Pagination";
import { StatusBadge } from "./ui/StatusBadge";

/**
 * 平台培训素材库的管理面（2026-12-23 改版：外链跳转 + 多级文件夹）。
 *
 * 工作台素材库展示本库上架且已填网址的素材。这里是唯一录入口：只填标题、
 * 说明、标签、所属文件夹、排序、上下架与跳转网址，不再上传文件。多级文件夹
 * 用于把同类素材归类（最多 5 级）；删除文件夹不删除素材，内容上移一级。
 * 存量素材没有网址，统一转为「待补网址」并下架，运营补填后重新上架。
 */
const PAGE_SIZE = 20;
const UNCATEGORIZED = "__none__";

type FolderRow = TrainingMaterialFolder & { depth: number };

function folderRowsOf(folders: TrainingMaterialFolder[]): FolderRow[] {
  const children = new Map<string, TrainingMaterialFolder[]>();
  for (const folder of folders) {
    const key = folder.parent_id || "";
    const siblings = children.get(key) ?? [];
    siblings.push(folder);
    children.set(key, siblings);
  }
  const rows: FolderRow[] = [];
  const walk = (parentId: string, depth: number) => {
    for (const folder of children.get(parentId) ?? []) {
      rows.push({ ...folder, depth });
      walk(folder.id, depth + 1);
    }
  };
  walk("", 0);
  return rows;
}

function descendantFolderIds(
  folderId: string,
  folders: TrainingMaterialFolder[],
): Set<string> {
  const children = new Map<string, string[]>();
  for (const folder of folders) {
    if (!folder.parent_id) continue;
    const list = children.get(folder.parent_id) ?? [];
    list.push(folder.id);
    children.set(folder.parent_id, list);
  }
  const blocked = new Set<string>([folderId]);
  const queue = [folderId];
  while (queue.length > 0) {
    const current = queue.shift();
    if (!current) continue;
    for (const child of children.get(current) ?? []) {
      if (blocked.has(child)) continue;
      blocked.add(child);
      queue.push(child);
    }
  }
  return blocked;
}

function newIdempotencyKey(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

type MaterialDraft = {
  mode: "create" | "edit";
  id: string;
  title: string;
  description: string;
  tagsInput: string;
  externalUrl: string;
  folderId: string;
  sortOrder: number;
  visible: boolean;
};

type FolderDraft = {
  mode: "create" | "edit";
  id: string;
  title: string;
  parentId: string;
  sortOrder: number;
};

function folderPathLabel(folder: FolderRow): string {
  return `${"— ".repeat(folder.depth)}${folder.title}`;
}

export function TrainingMaterialsPage({
  readOnly = false,
}: {
  readOnly?: boolean;
}) {
  const [items, setItems] = useState<TrainingMaterialItem[]>([]);
  const [folders, setFolders] = useState<TrainingMaterialFolder[]>([]);
  const [tagFacet, setTagFacet] = useState<string[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [folderFilter, setFolderFilter] = useState("");
  const [tagFilter, setTagFilter] = useState("");
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false);
  const [materialDraft, setMaterialDraft] = useState<MaterialDraft | null>(
    null,
  );
  const [materialKey, setMaterialKey] = useState("");
  const [folderDraft, setFolderDraft] = useState<FolderDraft | null>(null);
  const [folderKey, setFolderKey] = useState("");
  const [pendingDelete, setPendingDelete] =
    useState<TrainingMaterialItem | null>(null);
  const [pendingFolderDelete, setPendingFolderDelete] =
    useState<TrainingMaterialFolder | null>(null);

  const load = useCallback(async () => {
    try {
      setLoading(true);
      setError("");
      const response = await listTrainingMaterials({
        limit: PAGE_SIZE,
        offset,
        folderId: folderFilter || undefined,
        tag: tagFilter || undefined,
        search: search || undefined,
      });
      setItems(response.items ?? []);
      setFolders(response.folders ?? []);
      setTagFacet(response.tag_facet ?? []);
      setTotal(response.total ?? response.items?.length ?? 0);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "读取培训素材失败");
    } finally {
      setLoading(false);
    }
  }, [offset, folderFilter, tagFilter, search]);

  useEffect(() => {
    void load();
  }, [load]);

  const folderRows = useMemo(() => folderRowsOf(folders), [folders]);
  const folderTitleById = useMemo(() => {
    const map = new Map<string, string>();
    for (const folder of folders) map.set(folder.id, folder.title);
    return map;
  }, [folders]);

  function folderTitle(folderId: string): string {
    if (!folderId) return "未分类";
    return folderTitleById.get(folderId) ?? "未分类";
  }

  function openMaterialCreate() {
    setError("");
    setMaterialKey(newIdempotencyKey("tm-create"));
    setMaterialDraft({
      mode: "create",
      id: "",
      title: "",
      description: "",
      tagsInput: "",
      externalUrl: "",
      folderId:
        folderFilter && folderFilter !== UNCATEGORIZED ? folderFilter : "",
      sortOrder: 0,
      visible: true,
    });
  }

  function openMaterialEdit(item: TrainingMaterialItem) {
    setError("");
    setMaterialKey(newIdempotencyKey("tm-edit"));
    setMaterialDraft({
      mode: "edit",
      id: item.id,
      title: item.title,
      description: item.description,
      tagsInput: item.tags.join("、"),
      externalUrl: item.external_url,
      folderId: item.folder_id,
      sortOrder: item.sort_order,
      visible: item.visible,
    });
  }

  function patchMaterialDraft(patch: Partial<MaterialDraft>) {
    setMaterialDraft((current) =>
      current ? { ...current, ...patch } : current,
    );
    setMaterialKey(newIdempotencyKey("tm-material"));
  }

  function openFolderCreate(parentId: string) {
    setError("");
    setFolderKey(newIdempotencyKey("tm-folder-create"));
    setFolderDraft({
      mode: "create",
      id: "",
      title: "",
      parentId,
      sortOrder: 0,
    });
  }

  function openFolderEdit(folder: TrainingMaterialFolder) {
    setError("");
    setFolderKey(newIdempotencyKey("tm-folder-edit"));
    setFolderDraft({
      mode: "edit",
      id: folder.id,
      title: folder.title,
      parentId: folder.parent_id,
      sortOrder: folder.sort_order,
    });
  }

  function patchFolderDraft(patch: Partial<FolderDraft>) {
    setFolderDraft((current) => (current ? { ...current, ...patch } : current));
    setFolderKey(newIdempotencyKey("tm-folder"));
  }

  async function submitMaterial(reason: string) {
    if (!materialDraft) return;
    const title = materialDraft.title.trim();
    if (!title) {
      setError("请填写标题。");
      return;
    }
    if (Array.from(title).length > 120) {
      setError("标题不超过 120 字。");
      return;
    }
    if (Array.from(materialDraft.description.trim()).length > 1000) {
      setError("说明不超过 1000 字。");
      return;
    }
    const tags = parseTagInput(materialDraft.tagsInput);
    const tagError = trainingTagError(tags);
    if (tagError) {
      setError(tagError);
      return;
    }
    const url = materialDraft.externalUrl.trim();
    // 新建必填网址；编辑时允许已下架的存量素材暂不填，但填写了就必须合法。
    if (materialDraft.mode === "create" || materialDraft.visible || url) {
      const urlError = trainingUrlError(url);
      if (urlError) {
        setError(urlError);
        return;
      }
    }
    if (!Number.isInteger(materialDraft.sortOrder)) {
      setError("排序权重必须为整数。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      if (materialDraft.mode === "create") {
        await createTrainingMaterial({
          title,
          description: materialDraft.description.trim(),
          tags,
          externalUrl: url,
          folderId: materialDraft.folderId || null,
          sortOrder: materialDraft.sortOrder,
          visible: materialDraft.visible,
          reason,
          idempotencyKey: materialKey,
        });
        setNotice(
          materialDraft.visible
            ? `「${title}」已新增并上架。`
            : `「${title}」已保存为下架草稿。`,
        );
      } else {
        await updateTrainingMaterial({
          id: materialDraft.id,
          title,
          description: materialDraft.description.trim(),
          tags,
          externalUrl: url || null,
          folderId: materialDraft.folderId || null,
          sortOrder: materialDraft.sortOrder,
          visible: materialDraft.visible,
          reason,
          idempotencyKey: materialKey,
        });
        setNotice(`「${title}」已更新。`);
      }
      setMaterialDraft(null);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "保存培训素材失败");
    } finally {
      setSaving(false);
    }
  }

  async function submitFolder(reason: string) {
    if (!folderDraft) return;
    const title = folderDraft.title.trim();
    if (!title) {
      setError("请填写文件夹名称。");
      return;
    }
    if (Array.from(title).length > 60) {
      setError("文件夹名称不超过 60 字。");
      return;
    }
    if (!Number.isInteger(folderDraft.sortOrder)) {
      setError("排序权重必须为整数。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      if (folderDraft.mode === "create") {
        await createTrainingMaterialFolder({
          title,
          parentId: folderDraft.parentId || null,
          sortOrder: folderDraft.sortOrder,
          reason,
          idempotencyKey: folderKey,
        });
        setNotice(`文件夹「${title}」已新建。`);
      } else {
        await updateTrainingMaterialFolder({
          id: folderDraft.id,
          title,
          parentId: folderDraft.parentId || null,
          sortOrder: folderDraft.sortOrder,
          reason,
          idempotencyKey: folderKey,
        });
        setNotice(`文件夹「${title}」已更新。`);
      }
      setFolderDraft(null);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "保存文件夹失败");
    } finally {
      setSaving(false);
    }
  }

  async function toggleVisible(item: TrainingMaterialItem) {
    setSaving(true);
    setError("");
    try {
      await updateTrainingMaterial({
        id: item.id,
        visible: !item.visible,
        reason: item.visible ? "临时下架" : "重新上架",
        idempotencyKey: newIdempotencyKey("tm-visible"),
      });
      setNotice(
        item.visible
          ? `「${item.title}」已下架。`
          : `「${item.title}」已重新上架。`,
      );
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "修改培训素材失败");
    } finally {
      setSaving(false);
    }
  }

  async function confirmDeleteMaterial(reason: string) {
    if (!pendingDelete) return;
    setSaving(true);
    setError("");
    try {
      await deleteTrainingMaterial({
        id: pendingDelete.id,
        reason,
        idempotencyKey: newIdempotencyKey("tm-delete"),
      });
      setNotice(`「${pendingDelete.title}」已删除。`);
      setPendingDelete(null);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "删除培训素材失败");
    } finally {
      setSaving(false);
    }
  }

  async function confirmDeleteFolder(reason: string) {
    if (!pendingFolderDelete) return;
    setSaving(true);
    setError("");
    try {
      await deleteTrainingMaterialFolder({
        id: pendingFolderDelete.id,
        reason,
        idempotencyKey: newIdempotencyKey("tm-folder-delete"),
      });
      setNotice(
        `文件夹「${pendingFolderDelete.title}」已删除，内容已上移一级。`,
      );
      if (folderFilter === pendingFolderDelete.id) {
        setFolderFilter(pendingFolderDelete.parent_id);
      }
      setPendingFolderDelete(null);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "删除文件夹失败");
    } finally {
      setSaving(false);
    }
  }

  const blockedFolderIds =
    folderDraft?.mode === "edit"
      ? descendantFolderIds(folderDraft.id, folders)
      : new Set<string>();
  const folderDialogOptions = folderRows.filter(
    (row) => !blockedFolderIds.has(row.id),
  );

  return (
    <>
      <ListPage
        ariaLabel="培训素材库"
        className="admin-training-materials-page"
        error={error}
        notice={notice}
        loading={loading}
        hasItems={items.length > 0}
        loadingText="正在读取培训素材…"
        emptyText={
          search || tagFilter || folderFilter
            ? "没有匹配的素材；换个关键词或清除筛选再试。"
            : "还没有培训素材；点「新增素材」录入第一条。"
        }
        actions={
          <header className="admin-training-toolbar">
            <p className="admin-hint">
              工作台「素材库」页面展示本库内容：这里录入外链素材（标题、标签、
              跳转网址），不再上传文件；支持按多级文件夹归类（最多 5 级）。
              客户只能点击卡片跳转到网址，不能下载文件。存量素材已转为「待补
              网址」并下架，补填网址后可重新上架；数字越大排在越前（同序按新→旧）。
            </p>
            <div className="admin-training-toolbar__row">
              <select
                aria-label="按文件夹筛选"
                className="admin-training-select"
                value={folderFilter}
                onChange={(event) => {
                  setFolderFilter(event.target.value);
                  setOffset(0);
                }}
              >
                <option value="">全部素材</option>
                <option value={UNCATEGORIZED}>未分类</option>
                {folderRows.map((row) => (
                  <option key={row.id} value={row.id}>
                    {folderPathLabel(row)}
                  </option>
                ))}
              </select>
              <input
                aria-label="搜索素材"
                className="admin-training-search"
                onChange={(event) => {
                  setSearch(event.target.value);
                  setOffset(0);
                }}
                placeholder="搜索标题、说明"
                type="search"
                value={search}
              />
              {!readOnly && materialDraft === null && folderDraft === null ? (
                <>
                  <button
                    className="admin-training-secondary"
                    disabled={saving}
                    type="button"
                    onClick={() => openFolderCreate("")}
                  >
                    新建文件夹
                  </button>
                  <button
                    className="admin-training-upload"
                    disabled={saving}
                    type="button"
                    onClick={openMaterialCreate}
                  >
                    新增素材
                  </button>
                </>
              ) : null}
            </div>
            {tagFacet.length > 0 ? (
              <fieldset
                aria-label="按标签筛选"
                className="admin-training-tags"
                style={{ border: 0, padding: 0, margin: 0 }}
              >
                {tagFacet.map((tag) => (
                  <button
                    key={tag}
                    type="button"
                    aria-pressed={tagFilter === tag}
                    className={tagFilter === tag ? "is-active" : undefined}
                    onClick={() => {
                      setTagFilter(tagFilter === tag ? "" : tag);
                      setOffset(0);
                    }}
                  >
                    #{tag}
                  </button>
                ))}
              </fieldset>
            ) : null}
            <section aria-label="素材文件夹" className="admin-training-folders">
              <strong>文件夹</strong>
              {folderRows.length === 0 ? (
                <span className="admin-hint">
                  还没有文件夹；可把同类素材放进同一个文件夹，支持多级。
                </span>
              ) : (
                <ul className="admin-training-folder-list">
                  {folderRows.map((folder) => (
                    <li
                      className="admin-training-folder-row"
                      key={folder.id}
                      style={{ paddingLeft: `${folder.depth * 18}px` }}
                    >
                      <span className="admin-training-folder-row__name">
                        {folder.title}
                      </span>
                      <small>{folder.material_count} 个素材</small>
                      {readOnly ? null : (
                        <span className="admin-training-folder-row__ops">
                          <button
                            disabled={saving}
                            type="button"
                            onClick={() => openFolderCreate(folder.id)}
                          >
                            新建子文件夹
                          </button>
                          <button
                            disabled={saving}
                            type="button"
                            onClick={() => openFolderEdit(folder)}
                          >
                            编辑
                          </button>
                          <button
                            className="is-danger"
                            disabled={saving}
                            type="button"
                            onClick={() => {
                              setError("");
                              setPendingFolderDelete(folder);
                            }}
                          >
                            删除
                          </button>
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </header>
        }
        pagination={
          <Pagination
            disabled={loading}
            limit={PAGE_SIZE}
            offset={offset}
            total={total}
            onPageChange={setOffset}
          />
        }
      >
        <ul aria-label="培训素材清单" className="admin-training-grid">
          {items.map((item) => (
            <article
              className="admin-training-card"
              data-kind="link"
              key={item.id}
            >
              <div className="admin-training-card__body">
                <strong>{item.title}</strong>
                {item.description ? <p>{item.description}</p> : null}
                <span className="admin-training-card__meta">
                  <em>{folderTitle(item.folder_id)}</em>
                  {item.external_url || "待补跳转网址"}
                </span>
                {item.tags.length > 0 ? (
                  <span className="admin-training-card__tags">
                    {item.tags.map((tag) => (
                      <i key={tag}>#{tag}</i>
                    ))}
                  </span>
                ) : null}
                <span className="admin-training-card__ops">
                  <strong>排序 {item.sort_order}</strong>
                  <StatusBadge tone={item.visible ? "good" : "neutral"}>
                    {item.visible ? "上架" : "已下架"}
                  </StatusBadge>
                  {item.external_url ? null : (
                    <StatusBadge tone="warn">待补网址</StatusBadge>
                  )}
                  <small>历史签发下载链接 {item.download_count} 次</small>
                </span>
              </div>
              {readOnly ? null : (
                <footer className="admin-training-card__actions">
                  <button
                    disabled={saving}
                    type="button"
                    onClick={() => openMaterialEdit(item)}
                  >
                    编辑
                  </button>
                  <button
                    disabled={saving}
                    type="button"
                    onClick={() => void toggleVisible(item)}
                  >
                    {item.visible ? "下架" : "上架"}
                  </button>
                  <button
                    className="is-danger"
                    disabled={saving}
                    type="button"
                    onClick={() => {
                      setError("");
                      setPendingDelete(item);
                    }}
                  >
                    删除
                  </button>
                </footer>
              )}
            </article>
          ))}
        </ul>
      </ListPage>
      {materialDraft !== null ? (
        <ConfirmDialog
          open
          title={
            materialDraft.mode === "create" ? "新增培训素材" : "编辑培训素材"
          }
          confirmLabel={
            materialDraft.mode === "create" ? "保存素材" : "保存修改"
          }
          description="素材库只保存外部跳转网址，不上传文件；上架前必须填写 http/https 完整网址。"
          busy={saving}
          error={error}
          level="reason"
          onClose={() => !saving && setMaterialDraft(null)}
          onConfirm={(reason) => void submitMaterial(reason)}
        >
          <div className="admin-training-form">
            <label>
              标题
              <input
                maxLength={120}
                value={materialDraft.title}
                onChange={(event) =>
                  patchMaterialDraft({ title: event.target.value })
                }
              />
            </label>
            <label>
              跳转网址
              <input
                placeholder="https://"
                value={materialDraft.externalUrl}
                onChange={(event) =>
                  patchMaterialDraft({ externalUrl: event.target.value })
                }
              />
            </label>
            <label>
              所属文件夹
              <select
                value={materialDraft.folderId}
                onChange={(event) =>
                  patchMaterialDraft({ folderId: event.target.value })
                }
              >
                <option value="">未分类</option>
                {folderRows.map((row) => (
                  <option key={row.id} value={row.id}>
                    {folderPathLabel(row)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              标签（必填 1-5 个，逗号/顿号分隔）
              <input
                list="training-tag-options"
                value={materialDraft.tagsInput}
                onChange={(event) =>
                  patchMaterialDraft({ tagsInput: event.target.value })
                }
              />
            </label>
            <datalist id="training-tag-options">
              {tagFacet.map((tag) => (
                <option key={tag} value={tag} />
              ))}
            </datalist>
            <label>
              说明
              <textarea
                maxLength={1000}
                rows={3}
                value={materialDraft.description}
                onChange={(event) =>
                  patchMaterialDraft({ description: event.target.value })
                }
              />
            </label>
            <label>
              排序权重
              <input
                type="number"
                value={materialDraft.sortOrder}
                onChange={(event) =>
                  patchMaterialDraft({
                    sortOrder: Number(event.target.value) || 0,
                  })
                }
              />
            </label>
            <label className="admin-training-check">
              <input
                checked={materialDraft.visible}
                type="checkbox"
                onChange={(event) =>
                  patchMaterialDraft({ visible: event.target.checked })
                }
              />
              立即上架（未填写跳转网址时不能上架）
            </label>
          </div>
        </ConfirmDialog>
      ) : null}
      {folderDraft !== null ? (
        <ConfirmDialog
          open
          title={folderDraft.mode === "create" ? "新建文件夹" : "编辑文件夹"}
          confirmLabel={
            folderDraft.mode === "create" ? "创建文件夹" : "保存修改"
          }
          description="文件夹用于把同类素材归类，支持多级（最多 5 级）；删除文件夹不会删除素材。"
          busy={saving}
          error={error}
          level="reason"
          onClose={() => !saving && setFolderDraft(null)}
          onConfirm={(reason) => void submitFolder(reason)}
        >
          <div className="admin-training-form">
            <label>
              文件夹名称
              <input
                maxLength={60}
                value={folderDraft.title}
                onChange={(event) =>
                  patchFolderDraft({ title: event.target.value })
                }
              />
            </label>
            <label>
              上级文件夹
              <select
                value={folderDraft.parentId}
                onChange={(event) =>
                  patchFolderDraft({ parentId: event.target.value })
                }
              >
                <option value="">顶层文件夹</option>
                {folderDialogOptions.map((row) => (
                  <option key={row.id} value={row.id}>
                    {folderPathLabel(row)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              排序权重
              <input
                type="number"
                value={folderDraft.sortOrder}
                onChange={(event) =>
                  patchFolderDraft({
                    sortOrder: Number(event.target.value) || 0,
                  })
                }
              />
            </label>
          </div>
        </ConfirmDialog>
      ) : null}
      <ConfirmDialog
        open={pendingFolderDelete !== null}
        title="删除文件夹"
        confirmLabel="确认删除"
        description={
          pendingFolderDelete
            ? `删除「${pendingFolderDelete.title}」后，里面的子文件夹与素材会上移一级${pendingFolderDelete.parent_id ? "" : "（回到未分类）"}，不会删除素材。`
            : ""
        }
        busy={saving}
        error={error}
        level="reason"
        onClose={() => !saving && setPendingFolderDelete(null)}
        onConfirm={(reason) => void confirmDeleteFolder(reason)}
      />
      <ConfirmDialog
        open={pendingDelete !== null}
        title="删除培训素材"
        confirmLabel="确认删除"
        description={
          pendingDelete
            ? `「${pendingDelete.title}」将立即对客户不可见；素材记录保留，误删可联系管理员恢复。`
            : ""
        }
        busy={saving}
        error={error}
        level="reason"
        onClose={() => !saving && setPendingDelete(null)}
        onConfirm={(reason) => void confirmDeleteMaterial(reason)}
      />
    </>
  );
}
