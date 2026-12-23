# 培训素材库（外链跳转 + 多级文件夹）

2026-12-23 改版：素材库不再上传或保存文件，改为保存**外部跳转网址**。管理端录入标题、说明、标签、所属文件夹、排序权重、上下架状态与跳转网址；客户在工作台「素材库」以图标文字卡片浏览，点击卡片后在软件端打开该网址（网页版新标签页，桌面端系统浏览器）。云存储上传、在线预览取链、自动封面与「复制直链」整体下线。

## 数据模型

- `training_material_folders`：多级文件夹树（`parent_id` 自引用，层级上限 5 级，同级不允许重名；排序权重高者在前，同序新→旧）。管理端创建，客户只读浏览。
- `training_materials` 新增：
  - `external_url`：跳转网址（仅接受 `http://` / `https://` 完整地址，最长 2048，服务端校验，数据库 CHECK 兜底方案与长度）。
  - `folder_id`：所属文件夹，可空（未分类）；一条素材最多归属一个文件夹。
- 旧存储列（`kind` / `object_key` / `content_type` / `file_suffix` / `size_bytes` / `sha256`）放宽为可空，历史行数据保留但不再读取；`ck_training_materials_storage_locator` 由「上架必须有网址」约束取代（`external_url IS NOT NULL OR visible = 0`）。
- 存量素材在迁移中统一置为下架（`visible = 0`），客户侧列表本来就只返回 `external_url IS NOT NULL` 的行；运营补填网址后可重新上架。
- 迁移 `20261223T1000_training_material_links` 降级为有损操作：存在没有历史存储定位的外链素材时显式拒绝，清理后仍可回退。

## 接口

### 管理端（`/api/control/training-materials`，写操作走四段契约）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/control/training-materials` | 列表（`folder_id` / `tag` / `search` / `limit` / `offset`）；响应带完整文件夹树与标签面；包含存量待补网址行 |
| POST | `/control/training-materials` | 新增外链素材（JSON）：`title`、`description`、`tags`、`external_url`、`folder_id`、`sort_order`、`visible` |
| PATCH | `/control/training-materials/{id}` | 部分更新；`external_url`/`folder_id` 支持显式 `null` 清空/移出文件夹；`title`/`description` 空串视为不改 |
| DELETE | `/control/training-materials/{id}` | 软删（记录保留） |
| POST | `/control/training-materials/folders` | 新建文件夹：`title`、`parent_id`、`sort_order` |
| PATCH | `/control/training-materials/folders/{id}` | 改名/移动/排序；禁止移动到自身或子孙，移动后总层级不超过 5 |
| DELETE | `/control/training-materials/folders/{id}` | 删除文件夹：子文件夹与素材上移一级；顶层文件夹内容回到未分类，**不删除素材** |

校验：标题 1-120 字；说明 ≤1000 字；标签必填 1-5 个（去除全部空白、单标签 ≤20 字）；网址仅 `http/https`；`visible=true` 时必须已填写网址。

### 客户侧（`/api/training-materials`，只读）

- `GET /training-materials`：仅返回未删除、已上架且已填网址的素材；支持 `tag`（逗号分隔 AND 语义）、`folder_id`（空=全部、`__none__`=未分类、其余=直接归属该文件夹的素材）、分页（每页 1-100）。响应包含 `items`、`folders`（仅保留子树至少 1 个可见素材的文件夹，`material_count` 为子树计数）、`tag_facet`（分页前全量聚合）与分页信息。
- 旧端点 `POST /training-materials/{id}/download-url`、`POST /training-materials/cover-urls`、`GET /control/training-materials/{id}/direct-link`、`GET /control/training-materials/cover-urls` 与 multipart 上传入口均已下线（旧版桌面端可继续查看列表，但点击新素材会提示不可用，升级后恢复）。

## 客户端交互

- 默认根视图显示全部可见素材与顶层文件夹；点进文件夹只显示直接归属该文件夹的素材及其子文件夹；面包屑可返回任意上级与「全部素材」。
- 点击卡片调用 `window.open(url, "_blank", "noopener,noreferrer")` 在软件端打开外部网址。
- 标签筛选、站内搜索、分页保持原有交互。

## 发布与回退

- 发布顺序：先升级 PostgreSQL（执行 `20261223T1000_training_material_links`），再发布 API 与网页/管理端；桌面端需随本版本发布才能获得文件夹导航与跳转体验。
- 回退：数据库存在外链素材（无历史存储定位）时迁移降级会显式拒绝；需要回退旧版应用时先清理外链素材或保留数据库只回退应用（旧版会把外链行视为不可用，历史存储行可恢复预览）。旧 COS 上的历史文件本次不做清理。
