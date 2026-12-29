# 开发导航

先从[项目说明](../../README.md)了解启动和验证方式，再按下面的业务入口阅读代码。此页按现有实现组织导航。

## 口播成片领取

新口播成片由用户直接从飞影播放或下载。服务端只保留任务回执和账务记录，不取回、转码或存储视频。已有 `result_asset_id` 的历史成片仍走原资产预览和下载。

- 任务列表、详情和刷新响应的 `available_actions` 含 `direct_result` 时，任务所有者打开详情后自动领取原链接，在原预览区点击封面播放。普通响应不返回成片地址。
- 预览、下载原片和复制链接共用完成时核验的飞影原链接。页面提示“视频生成后，请尽快下载原片。”旧版桌面端请使用同一账号在网页版任务中心打开详情。预览文档单独采用 no-referrer 策略，切换任务、账号或角色清除本次链接。
- `POST /api/oral/tasks/{task_id}/result-link` 无请求体。仅任务所有者的非审计会话可领取可见任务。接口校验交付状态和 HTTPS 地址，返回 `{"url":"飞影原片地址"}` 和 `Cache-Control: private, no-store`。链接持有者可直接访问，请勿写入日志、持久化到客户端或发给无关人员。
- 审计账号返回 403，任务不可见返回 404，当前状态不允许领取返回 409。成功任务的“重新获取链接”只重新读取原链接，不查单、不续期、不重新生成、冻结或结算。
- `archive_retry` 只允许原已提交且有订单号的失败任务通过 `POST /api/oral/tasks/{task_id}/archive-retry` 重新核对原订单。沿用原状态名和队列约束。缺少有效回执时保留冻结，禁止自动重新下单。成功时服务端在一个事务内保存交付结果，按原计价快照与回执秒数结算并释放差额。领取本身不触发支付。

## 复刻任务列表接口

[一键自动复刻业务流程与故障处理](一键自动复刻业务流程与故障处理.md)说明时长分流、费用确认、任务恢复和上线验收，可配合[只读巡检 SQL](replica-pipeline-check.sql)排查。

- `GET /api/viral/replica-pipelines?limit=20&cursor=…` 返回当前账号的 `items`、`nextCursor` 和 `total`，包含尚未创建成片批次的复刻。按提交时间与任务 ID 倒序翻页，首次请求省略游标；可选 `project_id` 只返回该项目的记录，`total` 随之只计该项目。每行提供 `id`、`title`、`status`、`progress`、受理时冻结的可选 `characterVersionId`（一键失败后转手动时沿用它）和可选的首帧质检数据、失败原因。已有站内封面或已抽取源开场时，分别提供 `coverUrl` 和 `sourceFrameAssetId`。无法确定历史失败阶段时，`progress.step` 为 0。
- 列表和详情共用服务端 `ReplicaSummary`。列表页 `ReplicaPage` 和详情 `ReplicaDetail` 通过 OpenAPI 生成，修改后运行 `npm run generate:api` 与 `npm run check:api`。详情另有确认信息和费用摘要。项目授权失效时 `projectId` 为 `null`，不返回顶层 `sourceFrameAssetId`。历史记录的标题来源、时长、关联批次及候选版本可以为空，客户端保留旧响应的缺省处理。
- `POST /api/viral/replica-pipelines/upload` 支持可选的 `source_filename`，用于在受理时保存本次上传文件的标题。相同幂等键再次发起沿用首次受理的标题。
- `GET /api/viral/replica-pipelines/{id}` 可从任一登录设备恢复同一条任务的进度与费用摘要。可选查询参数 `include_delivery=true` 在批次、项目和本人归属一致并通过批次鉴权时返回 `delivery`，含批次编号、数量、进度、实扣与退回积分，以及选择成片所需的状态、替代关系、资产编号和直连标志。默认不附带。老服务缺少该字段或编号与 `batchId` 不一致时仍按原编号读取批次。普通生成批次列表仅向对应复刻的所有者返回 `replica_pipeline_id` 以合并展示。
- 列表与详情用 `firstFrame.reviewState` 或顶层 `reviewState` 的 `submission_uncertain` 标记首帧或成片待核对。仅在对应的在途状态下展示，核对期间保留原任务。
- `NEEDS_REVIEW_SETTLED` 额外返回目标条数 `quantity`、有效交付条数 `deliverableCount`、当前是否允许重做 `canRegenerate`。已全部恢复时先等待主任务同步。此时旧页面调用 `POST …/regenerate` 或 `POST …/accept-partial` 将收到 HTTP 409 和 `REPLICA_PIPELINE_ALREADY_RECOVERED`，应刷新原任务。
- `PATCH /api/viral/replica-pipelines/{id}/title` 接受 `{"title": "新作品名"}`，返回 `id` 和 `title`。标题长度为 1 至 120 个字符。

## 人工修订分镜后生成首帧

在原项目保存分镜后，调用 `POST /api/projects/{project_id}/first-frame-tasks` 时将保存结果的版本 ID 放入可选字段 `shot_card_version_id`。只有异步排队接口支持该字段。未指定版本的旧请求沿用原拆解结果。

- 指定版本必须是本项目最新分镜，且关联最新拆解。版本过期返回 HTTP 409 和 `FIRST_FRAME_CANDIDATES_STALE`。所选源画面须在第一段分镜内且时间为 0 至 1 秒，超出范围返回 HTTP 409 和 `FIRST_FRAME_ALIGNMENT_REQUIRED`。这条校验只对带分镜版本的请求生效；不带版本的请求出图前不做这条校验，合成提示词时超过 1 秒或不在第一镜头内的选帧需要填写开场衔接，否则同样返回该 409。
- 网络重试应复用原 `idempotency_key` 和所有原参数。对同一键增加、更改或省略原有分镜版本会返回 HTTP 409 和 `FIRST_FRAME_TASK_IDEMPOTENCY_CONFLICT`。排队后若分镜或拆解已更新，后台准备生成时会停止本次任务，返回 `FIRST_FRAME_TASK_INPUTS_CHANGED`。

## 手动复刻与拆解后的首帧复用

导入项目未出现在最近项目列表时，用当前账号按项目 ID 补查。首帧和文案共同使用项目的 `reference_asset_id`。优先复用拆解结果，主动重新拆解仍按原规则计费。

1. `GET /api/projects/{project_id}/first-frames/latest` 对过期候选仍返回 HTTP 409 和 `FIRST_FRAME_CANDIDATES_STALE`。同一原片重新拆解后，源画面、人物版本、参考图绑定及授权仍有效时，响应附带 `detail.reuse`。客户端将其 `analysis_version_id`、`shot_card_version_id` 和 `candidates_version_id` 分别与当前拆解、分镜及历史列表首项核对，再展示旧图。旧确认不能直接用于新分镜。
2. 用户核对图片并点击「免费复用此首帧」后，向 `POST /api/projects/{project_id}/first-frames/confirm` 提交 `first_frame_asset_id`，同时携带 `reuse_analysis_version_id`、`reuse_shot_card_version_id` 和 `first_frame_candidates_version_id`。服务端重新校验三项版本以及素材、人物和项目权限。部分传参返回 422，输入变化或相关任务在途返回 409，需要重新读取。
3. 成功后只记录人工确认和审计，返回的 `first_frame_selection.payload.reuse` 保存复核的版本。重复确认同一选择返回原记录。原候选和图片保持不变，复用不会创建生图任务或预占积分。编译必须使用新分镜。主动选择「付费重新生成」按正常生图流程报价和计费。

## 目录职责

| 目录 | 内容与使用方式 |
| --- | --- |
| [client](../../client/) | React 客户工作台、管理端、Tauri 桌面外壳 |
| [server](../../server/) | FastAPI 路由、业务服务、Worker、数据库迁移及后端测试 |
| [e2e](../../e2e/) | 跨前后端的浏览器验收 |
| [scripts](../../scripts/) | 开发环境、检查、CI 与发行辅助脚本 |
| [deploy](../../deploy/) | 容器、nginx、systemd 与发布回退配置 |
| [docs](../adr/) | 架构决策记录（ADR）与决策记录 |
| [video-reverse-prompt-script-firstframe](../../video-reverse-prompt-script-firstframe/) | 独立视频拆解 Skill 源码；不属于在线后端 |

使用 VS Code 等兼容编辑器时，可打开仓库根目录的 [video-replica.code-workspace](../../video-replica.code-workspace)，分栏浏览前端、后端、文档、脚本、部署与 E2E。所有路径相对仓库，支持任意独立 worktree。

## 前端怎么读

| 关注点 | 起点 |
| --- | --- |
| 客户入口、登录与会话 | [main.tsx](../../client/src/main.tsx) → [RootApp.tsx](../../client/src/RootApp.tsx) → [customer](../../client/src/customer/) |
| 工作台导航与页面组合 | [studio/StudioWorkspace.tsx](../../client/src/studio/StudioWorkspace.tsx) |
| 项目、拆解与分镜工作区 | [App.tsx](../../client/src/App.tsx)、[AnalysisWorkspace.tsx](../../client/src/AnalysisWorkspace.tsx)、[ProjectDetailFlow.tsx](../../client/src/ProjectDetailFlow.tsx) |
| 人物库与场景形象 | [CharacterLibrary.tsx](../../client/src/CharacterLibrary.tsx)、[CharacterScenePanel.tsx](../../client/src/CharacterScenePanel.tsx) |
| 视频生成、参数与结果 | [GenerationComposer.tsx](../../client/src/GenerationComposer.tsx)、[GenerationLauncher.tsx](../../client/src/GenerationLauncher.tsx)、[VideoResultStage.tsx](../../client/src/VideoResultStage.tsx) |
| 管理端 | [admin-main.tsx](../../client/src/admin-main.tsx) → [AdminApp.tsx](../../client/src/AdminApp.tsx) → [admin](../../client/src/admin/) |
| API 请求与类型 | [api.ts](../../client/src/api.ts)、[api.admin.ts](../../client/src/api.admin.ts)、[generated/api.ts](../../client/src/generated/api.ts) |
| 桌面系统能力 | [src-tauri/src/lib.rs](../../client/src-tauri/src/lib.rs)、[下载](../../client/src-tauri/src/video_downloads.rs)、[发布账号](../../client/src-tauri/src/publish_accounts.rs) |

组件测试与组件同目录，名称为 `*.test.ts` / `*.test.tsx`；公共测试设置在 [client/src/test](../../client/src/test/)。`src/generated/api.ts` 由 OpenAPI 生成，不手改。界面展示资产放 `client/public/` 或 `client/src/assets/`。

管理端的三个 GET 列表 `/api/control/customer-sessions/live`、`/api/control/customers/{user_id}/sessions` 和 `/api/control/audit-log` 沿用 `AdminReader`。成功响应统一返回 `items`、`total`、`limit`、`offset`。明细类型由服务端的 `CustomerSessionListItem` 和 `AuditLogItem` 生成，旧审计记录允许缺少可选字段。导出仍单独校验 `AdminExporter`。

## 后端怎么读

先看 [app/main.py](../../server/app/main.py) 的应用启动与路由注册，再读对应 `*_routes.py`，沿调用进入业务模块；测试在 [server/tests](../../server/tests/)。

| 业务 | 路由与业务实现 |
| --- | --- |
| 参考视频拆解 | [analysis_routes.py](../../server/app/analysis_routes.py)、[analysis.py](../../server/app/analysis.py) |
| 人物、首帧与提示词 | [character_routes.py](../../server/app/character_routes.py)、[first_frames.py](../../server/app/first_frames.py)、[h3_prompts.py](../../server/app/h3_prompts.py)、[prompt_rules](../../server/app/prompt_rules/) |
| 生成与异步执行 | [generation_routes.py](../../server/app/generation_routes.py)、[generation.py](../../server/app/generation.py)、[generation_worker.py](../../server/app/generation_worker.py) |
| 数字人口播 | [oral_routes.py](../../server/app/oral_routes.py)、[oral.py](../../server/app/oral.py)、[oral_worker.py](../../server/app/oral_worker.py) |
| 发布与交付 | [publish_routes.py](../../server/app/publish_routes.py)、[publish_delivery.py](../../server/app/publish_delivery.py)、[publish_worker.py](../../server/app/publish_worker.py)、[publishers](../../server/app/publishers/) |
| 采集与文案 | [viral_collection.py](../../server/app/viral_collection.py)、[script_from_audio.py](../../server/app/script_from_audio.py)、[script_rewrite.py](../../server/app/script_rewrite.py) |
| 身份与会话 | [customer_auth.py](../../server/app/customer_auth.py)、[customer_session_service.py](../../server/app/customer_session_service.py)、[customer_fence.py](../../server/app/customer_fence.py) |
| 钱包与计费 | [wallet_routes.py](../../server/app/wallet_routes.py)、[usage_billing.py](../../server/app/usage_billing.py)、[billing_meter.py](../../server/app/billing_meter.py) |
| 数据、配置与媒体 | [db_pg.py](../../server/app/db_pg.py)、[settings.py](../../server/app/settings.py)、[storage.py](../../server/app/storage.py) |

数据库迁移保留在 [server/migrations](../../server/migrations/)，已发布迁移不改名。离线维护脚本在 [server/scripts](../../server/scripts/)，适用范围见各脚本自身的说明。

### 账务来源迁移与回退

[20261226T1000_billing_task_facts](../../server/migrations/versions/20261226T1000_billing_task_facts.py) 让分析、复刻提示词和两类人物任务记录来源类型。改写代重试绑定本次计费单。历史单据只读取可唯一确认的来源，冲突时保留原账，人工核对任务、操作人、轮次和流水。不得按付款人或同号任务直接补写。

升级前核对可恢复备份并暂停任务受理、维护及对账进程。检查 `billing_reconciliation_items` 中状态为 `OPEN` 或 `ESCALATED`、非空 `billing_operation_id` 是否重复，发现重复时先核账。迁移在事务内替换队列唯一索引，会锁表。迁移完成后先核对账单、钱包和预留，再一起启动配套 API 与工作进程。旧进程使用的冲突键已失效，禁止跨版本混跑。

回退前再次停写。无来源标记、无改写绑定、无同服务同号同轮的多条活跃记录时可降级到上一版本再恢复旧进程。已有上述证据时降级会失败并回滚，保留新结构和配套进程，采用前向修复。不得为了回退清空来源或删除队列记录。

## 开发入口与资料归位

命令在仓库根目录运行，定义以 [package.json](../../package.json) 为准：

| 工作 | 命令或入口 |
| --- | --- |
| 安装前端依赖 | `npm ci` |
| 启动前端 | `npm run dev:client` |
| 启动 API | `npm run dev:server` |
| 启动生成 Worker | `npm run dev:worker` |
| 启动发布 Worker | `npm run dev:publish-worker` |
| 本地静态与测试门 | `npm run check:static`；完整要求见 [AGENTS.md](../../AGENTS.md) |
| 隔离 PostgreSQL 全量验证 | `npm run check:sharded`；资源清理遵守工作区 AGENTS.md |
| 发布前检查 | [customer_release_preflight.py](../../scripts/customer_release_preflight.py)；不是启动开发环境的命令 |
| CI 与发行辅助 | [scripts/ci](../../scripts/ci/)、[scripts/release](../../scripts/release/) |

新资料按用途放置：架构与决策记录在 `docs/`，本地临时截图和日志在被忽略的 `output/`。

业务源码路径、构建入口和迁移名称保持既有合同。

## 生成批次的错误编号

`GET /api/generation-batches` 与 `GET /api/generation-batches/{batch_id}` 的任务新增可选字段 `short_ref`。只在失败、提交不确定、状态未知或归档失败时，按原有单号查询的任务归属和角色权限提供。批次可读并不授予其他创建者的错误编号读取权。API Key 请求不返回该字段。响应不包含内部诊断详情，附带编号时禁止缓存。

客户端遇到旧服务、缺失或格式无效的编号仍使用 `GET /api/task-references/VIDEO/{task_id}`，查询失败沿用任务编号。编号查询不写入任务、钱包或账本。
