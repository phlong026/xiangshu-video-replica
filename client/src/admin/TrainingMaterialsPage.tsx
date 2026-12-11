import { useCallback, useEffect, useRef, useState } from "react";
import {
  deleteTrainingMaterial,
  fetchTrainingMaterialCoverUrls,
  fetchTrainingMaterialDirectLink,
  listTrainingMaterials,
  type TrainingMaterialItem,
  type TrainingMaterialKind,
  updateTrainingMaterial,
} from "../api.admin";
import { TrainingMaterialUploadDialog } from "./TrainingMaterialUploadDialog";
import { parseTagInput } from "./trainingMaterialForm";
import { ConfirmDialog } from "./ui/ConfirmDialog";
import { ListPage } from "./ui/ListPage";
import { Pagination } from "./ui/Pagination";
import { StatusBadge } from "./ui/StatusBadge";
import { formatDateTime } from "./ui/vocabulary";

/**
 * IA 改版第 5 项：平台培训素材库的管理面。
 *
 * 工作台素材库已整体替换为本库的只读视图（产品拍板彻底替换，2026-11-01），
 * 这里是唯一上传口：视频 / 音频 / 图片 / 文档四组白名单格式，标签必填
 * （1-5 个，驱动客户侧的分类筛选），支持格式分组与标签筛选，可复制分享用
 * 直链（30 分钟时效）。kind 由文件类型推导，上传侧不提供手填，避免栏目错位。
 * 上传时服务端自动生成封面（视频抽帧/图片复用原文件）；客户侧下载已下线
 * （2026-12-11），只保留在线预览。
 */
const PAGE_SIZE = 20;

const KIND_TABS: Array<{ id: "" | TrainingMaterialKind; label: string }> = [
  { id: "", label: "全部" },
  { id: "video", label: "视频" },
  { id: "audio", label: "音频" },
  { id: "image", label: "图片" },
  { id: "doc", label: "文档" },
];

function formatSizeMb(sizeBytes: number): string {
  const mb = sizeBytes / (1024 * 1024);
  return mb >= 1
    ? `${mb.toFixed(2)} MB`
    : `${(sizeBytes / 1024).toFixed(1)} KB`;
}

type EditDraft = {
  item: TrainingMaterialItem;
  title: string;
  description: string;
  tagsInput: string;
  sortOrder: number;
};

export function TrainingMaterialsPage({
  readOnly = false,
}: {
  readOnly?: boolean;
}) {
  const [items, setItems] = useState<TrainingMaterialItem[]>([]);
  const [tagFacet, setTagFacet] = useState<string[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [kindTab, setKindTab] = useState<"" | TrainingMaterialKind>("");
  const [tagFilter, setTagFilter] = useState("");
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [uploadOpen, setUploadOpen] = useState(false);
  const [editing, setEditing] = useState<EditDraft | null>(null);
  const [editKey, setEditKey] = useState("");
  const [pendingDelete, setPendingDelete] =
    useState<TrainingMaterialItem | null>(null);
  const [saving, setSaving] = useState(false);
  // 自动封面直链（30 分钟防盗链）：按当前页批量签发，供运营核对生成结果。
  const [coverUrls, setCoverUrls] = useState<Record<string, string>>({});
  const coverRequestInFlight = useRef(false);

  const load = useCallback(async () => {
    try {
      setLoading(true);
      setError("");
      const response = await listTrainingMaterials({
        limit: PAGE_SIZE,
        offset,
        kind: kindTab || undefined,
        tag: tagFilter || undefined,
        search: search || undefined,
      });
      setItems(response.items);
      setTagFacet(response.tag_facet ?? []);
      setTotal(response.total ?? response.items.length);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "读取培训素材失败");
    } finally {
      setLoading(false);
    }
  }, [offset, kindTab, tagFilter, search]);

  useEffect(() => {
    void load();
  }, [load]);

  // 当前页带封面的素材批量签发直链；失败静默（封面区回退类型占位）。
  useEffect(() => {
    if (loading || coverRequestInFlight.current) return;
    const needed = items.filter(
      (item) => item.has_cover && !coverUrls[item.id],
    );
    if (needed.length === 0) return;
    coverRequestInFlight.current = true;
    fetchTrainingMaterialCoverUrls(needed.map((item) => item.id))
      .then((urls) => {
        setCoverUrls((current) => ({ ...current, ...urls }));
      })
      .catch(() => {
        // 签发失败不打断管理列表：封面区保持占位，刷新重试。
      })
      .finally(() => {
        coverRequestInFlight.current = false;
      });
  }, [items, coverUrls, loading]);

  function openEdit(item: TrainingMaterialItem) {
    setEditing({
      item,
      title: item.title,
      description: item.description,
      tagsInput: item.tags.join("、"),
      sortOrder: item.sort_order,
    });
    setEditKey(`tm-${Date.now()}-${Math.random().toString(36).slice(2)}`);
  }

  async function submitEdit(reason: string) {
    if (!editing) return;
    const tags = parseTagInput(editing.tagsInput);
    if (tags.length < 1) {
      setError("请至少保留 1 个标签。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      await updateTrainingMaterial({
        id: editing.item.id,
        title: editing.title.trim(),
        description: editing.description.trim(),
        tags,
        sortOrder: editing.sortOrder,
        reason,
        idempotencyKey: editKey,
      });
      setNotice("培训素材已更新。");
      setEditing(null);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "修改培训素材失败");
    } finally {
      setSaving(false);
    }
  }

  async function toggleVisible(item: TrainingMaterialItem, reason: string) {
    setSaving(true);
    setError("");
    try {
      await updateTrainingMaterial({
        id: item.id,
        visible: !item.visible,
        reason,
        idempotencyKey: `tm-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      });
      setNotice(
        item.visible
          ? `「${item.title}」已下架。`
          : `「${item.title}」已上架。`,
      );
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "修改培训素材失败");
    } finally {
      setSaving(false);
    }
  }

  async function copyDirectLink(item: TrainingMaterialItem) {
    setError("");
    try {
      const link = await fetchTrainingMaterialDirectLink(item.id);
      const minutes = Math.max(
        1,
        Math.round((Number(link.expires_at) - Date.now() / 1000) / 60),
      );
      try {
        await navigator.clipboard.writeText(link.url);
        setNotice(`「${item.title}」直链已复制，约 ${minutes} 分钟后失效。`);
      } catch {
        // 剪贴板不可用（桌面壳限制等）时展示链接让运营手动复制。
        setNotice(`直链（约 ${minutes} 分钟后失效）：${link.url}`);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "获取直链失败");
    }
  }

  async function confirmDelete(reason: string) {
    if (!pendingDelete) return;
    setSaving(true);
    setError("");
    try {
      await deleteTrainingMaterial({
        id: pendingDelete.id,
        reason,
        idempotencyKey: `tm-${Date.now()}-${Math.random().toString(36).slice(2)}`,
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
          search || tagFilter || kindTab
            ? "没有匹配的素材；换个关键词或清除筛选再试。"
            : "还没有培训素材；点「上传素材」发布第一条。"
        }
        actions={
          <header className="admin-training-toolbar">
            <p className="admin-hint">
              工作台「素材库」页面展示本库内容：这里统一上传培训视频、音频、
              图片与文档，客户只能在线预览（下载已下线）；上传时自动生成封面
              （视频抽帧/图片复用原文件），无封面的行会以类型图标展示。数字越大
              排在越前（同序按新→旧）；标签必填，客户按标签筛选内容。
            </p>
            <div className="admin-training-toolbar__row">
              <div
                role="tablist"
                aria-label="格式分组"
                className="admin-training-tabs"
              >
                {KIND_TABS.map((entry) => (
                  <button
                    key={entry.id || "all"}
                    type="button"
                    role="tab"
                    aria-selected={kindTab === entry.id}
                    className={kindTab === entry.id ? "is-active" : undefined}
                    onClick={() => {
                      setKindTab(entry.id);
                      setOffset(0);
                    }}
                  >
                    {entry.label}
                  </button>
                ))}
              </div>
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
              {!readOnly && editing === null ? (
                <button
                  className="admin-training-upload"
                  type="button"
                  onClick={() => setUploadOpen(true)}
                >
                  上传素材
                </button>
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
              data-kind={item.kind}
              key={item.id}
            >
              <div className="admin-training-card__cover" data-kind={item.kind}>
                {coverUrls[item.id] ? (
                  <img alt="" loading="lazy" src={coverUrls[item.id]} />
                ) : (
                  <span
                    aria-hidden="true"
                    className="admin-training-card__cover-mark"
                  >
                    {item.kind_label}
                  </span>
                )}
              </div>
              <div className="admin-training-card__body">
                <strong>{item.title}</strong>
                {item.description ? <p>{item.description}</p> : null}
                <span className="admin-training-card__meta">
                  <em data-kind={item.kind}>{item.kind_label}</em>
                  {formatSizeMb(item.size_bytes)} ·{" "}
                  {formatDateTime(item.created_at)}
                  {item.created_by ? ` · ${item.created_by}` : ""}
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
                  <StatusBadge tone={item.has_cover ? "good" : "neutral"}>
                    {item.has_cover ? "已生成封面" : "无封面"}
                  </StatusBadge>
                  <small>历史签发下载链接 {item.download_count} 次</small>
                </span>
              </div>
              {readOnly ? null : (
                <footer className="admin-training-card__actions">
                  <button
                    disabled={saving}
                    type="button"
                    onClick={() => void copyDirectLink(item)}
                  >
                    复制直链
                  </button>
                  <button
                    disabled={saving}
                    type="button"
                    onClick={() => openEdit(item)}
                  >
                    编辑
                  </button>
                  <button
                    disabled={saving}
                    type="button"
                    onClick={() =>
                      void toggleVisible(
                        item,
                        item.visible ? "临时下架" : "重新上架",
                      )
                    }
                  >
                    {item.visible ? "下架" : "上架"}
                  </button>
                  <button
                    className="is-danger"
                    disabled={saving}
                    type="button"
                    onClick={() => setPendingDelete(item)}
                  >
                    删除
                  </button>
                </footer>
              )}
            </article>
          ))}
        </ul>
      </ListPage>
      {uploadOpen && !readOnly ? (
        <TrainingMaterialUploadDialog
          tagOptions={tagFacet}
          onClose={() => setUploadOpen(false)}
          onUploaded={(title, visible) => {
            setUploadOpen(false);
            setNotice(
              visible
                ? `「${title}」已上传并上架。`
                : `「${title}」已保存为草稿。`,
            );
            void load();
          }}
        />
      ) : null}
      {editing !== null ? (
        <ConfirmDialog
          open
          title="编辑培训素材"
          confirmLabel="保存修改"
          description="修改标题、说明、标签与排序；上下架请用列表上的开关。"
          busy={saving}
          error={error}
          level="reason"
          onClose={() => !saving && setEditing(null)}
          onConfirm={(reason) => void submitEdit(reason)}
        >
          <label>
            标题
            <input
              value={editing.title}
              onChange={(event) =>
                setEditing({ ...editing, title: event.target.value })
              }
              maxLength={120}
            />
          </label>
          <label>
            标签（必填 1-5 个，逗号/顿号分隔）
            <input
              value={editing.tagsInput}
              onChange={(event) =>
                setEditing({ ...editing, tagsInput: event.target.value })
              }
              list="training-tag-options"
            />
          </label>
          <label>
            说明
            <textarea
              value={editing.description}
              onChange={(event) =>
                setEditing({ ...editing, description: event.target.value })
              }
              rows={3}
              maxLength={1000}
            />
          </label>
          <label>
            排序权重
            <input
              type="number"
              value={editing.sortOrder}
              onChange={(event) =>
                setEditing({
                  ...editing,
                  sortOrder: Number(event.target.value) || 0,
                })
              }
            />
          </label>
        </ConfirmDialog>
      ) : null}
      <ConfirmDialog
        open={pendingDelete !== null}
        title="删除培训素材"
        confirmLabel="确认删除"
        description={
          pendingDelete
            ? `「${pendingDelete.title}」将立即对客户不可见且无法再签发链接；文件保留在存储中，误删可联系管理员恢复。`
            : ""
        }
        busy={saving}
        error={error}
        level="reason"
        onClose={() => !saving && setPendingDelete(null)}
        onConfirm={(reason) => void confirmDelete(reason)}
      />
    </>
  );
}
