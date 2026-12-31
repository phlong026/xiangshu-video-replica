# 白标多租户 SaaS 平台重构需求及工程实施任务书 V1.0

> 文档编号：WL-SAAS-20261204-V1.0  
> 状态：**产品需求基线已确认；技术实施方案待专项评审；B00 未关闭，禁止据此直接上线。**  
> 仓库：`phlong026/xiangshu-video-replica` · 主分支 `main`  
> 本次上传前复核的代码基准：[c0a20bbd3d5b](https://github.com/phlong026/xiangshu-video-replica/commit/c0a20bbd3d5b3cfd2c4508c41200a3ebf35fde23)  
> 既往专项审计基准：bc81951126c10cbf7b91d9d7563294a6b99eff14（2026-11-27）；已复核新基线的核心身份、钱包、表目录及路由模块目录。  
> 迁移测试记录的当前链尾：20261203T1100_replica_pipeline_list_indexes。  
> 编制日期：2026-12-04。适用对象：产品负责人、后端/前端开发 Agent、数据库工程师、独立评审与测试人员。  
> 范围：本文件为设计及执行任务书；不代表任何业务代码、数据库迁移或 CI 已执行。

## 0. 阅读规则与当前证据

- **已确认需求**是产品基线；**建议设计**是待专项评审的实现路径；**待核销**不是已完成或已证实的漏洞。
- 当前远程仓库复核：`server/tests/test_cw056_supported_head_matrix.py` 的 HEAD_TABLE_NAMES 提取为 146 个唯一表名；`server/app/main.py` 提取 82 个 router import；`client/src/AdminApp.tsx` 为 23 个导航项（经营5、客户7、生成运维6、内容2、系统3）。这是目录证据，不是生产数据库证明，也不是逐接口权限测试。
- 之前审计发现：后台读权限主要用于前端显示（已有个别服务端细粒度读门禁），旧运营模板权限较宽；子账号缺少权限行默认为全开；资源访问存在基于用户的所有权校验。不得将这些静态发现扩大为所有接口均已越权。
- 附件 A/B/C 是同一份文档的索引与实施映射。A 为精确表目录加初步分类，B 为精确模块目录加目标权限，C 为核心 UI 路由和组件映射；逐 DDL、逐 handler 及完整组件依赖需在 B00 生成机器化证据。
- 本次不新增财务、内容、审计等独立账号；不删历史审计、财务、成本、退款记录；不新增独立部署、域名、小程序主体、CRM/客资业务或未核实的营销线索功能。既有客户管理页中“客户”通常指软件账户，禁止无依据地扩展为公司下游客户管理。
- 开源复用：优先沿用本仓库 FastAPI、PostgreSQL、Alembic、React、会话、账务、资源授权与测试基础。B00 比较 PostgreSQL 官方 RLS（https://www.postgresql.org/docs/current/ddl-rowsecurity.html ）、FastAPI 依赖（https://fastapi.tiangolo.com/tutorial/dependencies/ ）、Alembic（https://alembic.sqlalchemy.org/ ）及成熟开源多租户实现；核查版本、许可证、维护、安全性和与 psycopg 事务池兼容性。未通过评审不得直接引入新的 RBAC/SaaS 框架。此前提及的第三方仓库仅为候选，不作为已验证依赖。

# 第一篇　产品需求与范围

## 1. 商业目标

一套平台面向多家公司提供 AI 视频生产服务。平台统一采购第三方 API、承担并核算实际调用成本，通过公司套餐或积分收费；公司管理员自行管理员工、品牌、作品、使用数据和消费额度。公司的业务数据和账户必须相互隔离。平台方不替公司开展日常创作运营。

## 2. 已确认的范围

| 项目 | 需求基线 |
|---|---|
| 商业模式 | 白标多租户 SaaS；一套部署服务多家公司 |
| 交付 | 平台控制台、公司管理后台、员工现有创作端 |
| 身份 | 平台超级管理员、公司管理员、公司员工，第一阶段每公司一位主管理员；一个用户仅一个有效租户 |
| 白标 | 公司名称、Logo、品牌色、登录页品牌信息；不做独立域名、独立部署或独立小程序主体 |
| AI 服务 | 统一 API 采购、模型及服务商配置、成本与售价均归平台 |
| 权益 | 按公司套餐或积分，员工共享公司积分、可配置个人额度 |
| 数据 | 公司管理员查看本公司所有员工业务、作品和消费数据；员工本人及显式授权资源；其他公司绝对不可见 |
| 旧角色 | 取消财务、内容、审计、运营模板作为独立登录身份；旧 SUB_ADMIN 不保留额外管理身份 |
| 业务 | 原视频创作、拆解、一键复刻、数字人、声音、发布、素材、作品、账号诊断、消息和积分业务保持兼容 |
| 不在范围 | 新 CRM、独立支付商户、定制模型 API Key、重写创作引擎、强制批量迁移未知归属账号 |

## 3. 三种身份与业务流程

1. 平台超管创建公司、设置品牌初始值、选定套餐/授权期限、开通唯一主管理员；同时原子建立租户、成员、钱包绑定及有效权益，失败则回滚；不允许创建第二个有效主管理员。
2. 公司主管理员登录后看到本公司标识、套餐、公司积分、员工与业务统计。可开通、停用、改名、重置员工密码、配置功能与月度额度；本公司已有员工在离职后保留作品及账务归属。
3. 员工登录现有创作工作台。有效授权取交集：公司状态与套餐 ∩ 员工状态与功能授权 ∩ 对象归属及资源许可 ∩ 余额及额度。新员工显式授权；不再依赖无权限行默认全部开放。
4. 员工提交任务，系统固化租户、操作者、原始付费钱包、计价快照及幂等键；预扣→提交上游→成功结算或失败释放；保留不确定提交的核对证据。
5. 平台超管可停用/续费/恢复公司；停用后阻断新业务和凭证；到期或停用时在途任务仍依原订单结算/退款并归档，不因停止登录而丢账或重复提交。到期只读策略建议保留历史与账单查看及续费入口；主动安全停用禁止普通业务访问，仅在明确授权的管理/恢复流程中查看。B05 评审锁定状态机。
6. 更换主管理员在单事务完成旧权限撤销、新主管理员绑定及会话撤销，禁止钱包、作品、订单随管理员账号变化而转移。公司不存在有效主管理员的异常状态由平台恢复，不能自行提升权限。

## 4. 权限矩阵

符号：全=平台范围；本=本公司；己=本人；授权=须有显式功能及资源权限；支持=临时、限范围、有理由、有期限的支持授权；禁止=默认拒绝。员工角色不因岗位名称（运营、业务、设计）而增加额外身份。

| 操作 | 平台超管 | 公司管理员 | 公司员工 |
|---|---|---|---|
| 公司开通/停用/续费、替换主管理员 | 全 | 禁止（可申请续费） | 禁止 |
| 公司品牌 | 初始/支持 | 本 | 只读展示 |
| 平台 API、模型、支付商户、COS、技术开关 | 全 | 禁止 | 禁止 |
| 平台真实成本、全局价格、套餐定义 | 全 | 禁止 | 禁止 |
| 公司套餐权益、实际售价 | 全 | 本只读/购买 | 必要的使用报价 |
| 员工开户/停用/密码重置 | 支持恢复（不代日常运营） | 本 | 禁止 |
| 员工功能及额度配置 | 公司级上限 | 本且不超过公司授权 | 禁止 |
| 公司项目、作品、任务、诊断 | 聚合/支持 | 本只读 | 己/授权 |
| 人物、声音、授权凭证 | 聚合/支持 | 本公司可见的业务信息 | 己/授权；仍需肖像及声音许可 |
| 视频、拆解、口播、素材等创作 | 禁止直接代创作 | 授权（使用同一业务门禁） | 授权 |
| 取消、重试、删除、发布 | 支持特定运维操作 | 本且显式操作权限 | 己/授权 |
| 发布账号秘密、上游 Token | 不返回原文 | 不返回原文 | 不返回原文 |
| 公司钱包、账单、员工消费 | 全（经营核算） | 本 | 己消费及可用额度 |
| 充值、套餐购买 | 平台核对及授权 | 本 | 禁止 |
| 公司钱包余额人工调账、退款审批 | 全，理由/幂等/审计 | 仅查看或申请 | 禁止 |
| 导出 | 按平台数据范围与专项授权 | 本范围、脱敏 | 己且授权 |
| 审计 | 全（保护敏感明细） | 本公司管理操作 | 仅本人必要记录 |

公司管理员“可查看”不意味着可以任意替员工发布、使用其肖像声音、删除历史作品或修改资金；写权限必须独立设计。平台超管默认只获取经营、成本、公司与服务运行数据，业务详情仅有显式支持授权。临时支持访问的最小范围、理由、期限、审核与记录需专项评审；无授权不得隐式绕过。

## 5. 产品界面与验收

- 平台控制台：平台总览、公司租户、套餐授权、API 与技术配置、成本计价、资金与对账、平台运营/生成运维、安全审计。首页 KPI：公司/活跃员工数量、平台现金收款、已确认收入、实际成本、毛利、到期与异常提醒；收入与现金流分开。
- 公司管理后台：公司工作台、员工管理、项目与作品、发布/诊断统计、公司积分与用量、套餐、品牌、公告培训及安全设置（视现有业务能力）。公司余额显示“积分”，不将其误写为人民币现金；公司管理员不见平台采购价和技术配置。
- 员工端：保留现有工作台、视频创作、爆款复刻、数字人、发布、作品、素材、消息/个人中心。授权未开通的功能隐藏或明确不可用，服务端拒绝仍然必需；不把概念效果图中的客资/线索作为新增需求。
- 三角色概念效果图已用于讨论，图中示例数据、岗位标签和品牌仅为设计示例，不是生产数据或已批准的全部功能。UI 复用现有设计系统，品牌覆盖有限白名单；不把图片当作权限或接口事实。

# 第二篇　技术架构与数据模型

## 6. 架构及安全边界

```mermaid
flowchart TD
    S[平台超级管理员] --> P[平台控制台]
    A[公司管理员] --> M[公司管理后台]
    E[公司员工] --> W[现有创作端]
    P --> PA[平台身份和API]
    M --> TA[租户身份和API]
    W --> TA
    TA --> G[租户状态 成员 功能 资源授权]
    PA --> H[平台专属服务或授权支持访问]
    G --> R[租户事务和 PostgreSQL RLS]
    H --> R
    R --> B[原业务表和唯一公司账本]
    G --> Q[异步任务和冻结归属]
    Q --> B
    Q --> U[平台统一AI供应商]
```

推荐共享 PostgreSQL、共享业务表与服务端租户上下文 + RLS，保留现有 FastAPI、psycopg 事务、Alembic、React 与独立管理端构建。禁止仅以前端过滤实现隔离。

- 身份权威：服务端加载用户、当前成员、租户状态和有效期；用户提供的 tenant_id、公司 slug、URL 或 Header 只是定位信息，绝不是授权。
- 资源权威：任务、项目、文件、计费主体创建时确定租户；关联父子记录必须一致。员工本人权限与公司级管理员查看权分开；允许共享的公共资源必须明确范围。
- 数据库防线：租户表、混合表、继承父表关系、联接、视图、导出、聚合及后台任务逐项评估 RLS。应用连接角色不可是 owner、superuser 或 BYPASSRLS；必要时 FORCE ROW LEVEL SECURITY。平台/维护/迁移/Worker 连接权限分别控制，不以全局豁免作为普通请求路径。
- 事务内通过参数化 set_config(..., true) 或等效 SET LOCAL 设置已验证的租户上下文；缺失/非法上下文默认拒绝。验证提交、回滚、连接归还与 A/B 复用后的清理；不要把客户端输入直接写入 RLS 上下文。
- 平台与租户接口明确分离，新接口建议 /api/platform/*、/api/tenant/*；员工保留现有 API 合同，经租户上下文收敛。旧 /api/control 等路由分阶段迁移；公司管理员绝不能借旧全局接口获取其他公司。
- 管理端独立 Cookie + CSRF 和客户 Session/Epoch/Lease 基础继续复用；会话身份不能使用旧角色 fallback 放行。停用、改密、移除成员后旧会话和 API Token 失效；进行中的高风险管理写入需事务内重新核验身份与授权。
- 维护/诊断日志脱敏，不回传 API Key、Cookie、认证密钥、真实密码、个人肖像原始信息；所有支持访问、配置变更、授权、调账、导出留审计。

## 7. 目标数据结构（建议，B01 评审冻结）

| 目标实体 | 字段及约束 |
|---|---|
| tenants（新） | id PK、唯一公开 slug/code、name、status、created_at、updated_at；状态及授权有效期不重复设多份真源 |
| tenant_memberships（新） | tenant_id FK、user_id FK、member_type（ADMIN/EMPLOYEE）、status、joined_at、revoked_at；同一用户最多一个有效租户；每租户至多一个有效 ADMIN（部分唯一索引）；开户/替换事务验证必须有一位主管理员 |
| tenant_branding（新） | tenant_id 唯一 FK、brand_name、logo_asset_id/受控资源引用、主品牌色、login_title、login_description、version、updated_by；上传限制、图片安全、非敏感展示白名单 |
| 公司套餐及权益（优先复用） | 评估 recharge_packages、software_licenses、customer_discounts；新增租户订阅、授权关系仅在现有表不能表达时采用；套餐版本快照、功能、期限、额度、状态 |
| 公司钱包（复用） | 保留 wallets 与 wallet_transactions 唯一权威账本；增加稳定、唯一的租户钱包绑定，逐步从 user_id 兼容键转为 tenant_id 归属；钱包和管理员身份不得耦合 |
| 员工授权（复用） | 扩展 sub_account_permissions、sub_account_quotas；旧记录显式迁移，不保留无行即全开作为新租户的默认规则 |
| 平台成本及定价（复用） | operation_cost_rates、operation_cost_records、billing_tariffs、billing_operations；分离真实成本、销售计价、现金收款与收入确认 |
| 审计（复用） | 扩展 audit_logs；包含实际 actor、租户（适用）、request_id、动作、资源、原因、脱敏前后值、时间；不删除旧数据 |

禁止为公司钱包新建一套平行账本与旧钱包同时记账；禁止无业务理由为所有 146 张表机械增加 tenant_id。根资源、子表、公共/私有混合数据的实际 DDL 与 FK 由 B00 核实。需要直接冗余 tenant_id 的高频查询/Worker/账务表须配合一致性复合 FK（父表唯一键 tenant_id+id）、索引与回填证据。父链继承必须有可证明的不可跨租户关联，不以当前用户组织动态回算历史数据。

## 8. 费用、套餐与账务

- 平台维护供应商真实成本、对公司销售的计费价、折扣、套餐有效期、赠送规则和支付配置；任何第三方 API Key 只在后端受控读取。
- 公司唯一钱包，保留 available/reserved 两类金额；员工是业务 actor，额度不是第二个可充值钱包。余额、扣款、退款用同一事实源，使用整型积分和现有货币最小单位/Decimal 规范，不使用浮点记账。
- 任务接受时固定 tenant_id、actor_user_id、wallet 归属、price snapshot、计费 operation 和幂等键；现有 RESERVE/SETTLE/RELEASE 等账本机制继续复用。并发扣款以事务锁/一致性约束保证可用余额与月度上限；套餐变更不追改旧快照。
- 支付回调以订单、签名、金额及上游交易唯一性为依据，不能接受调用方指定的公司钱包；重复回调只入账一次。
- 失败释放、取消、上游已提交但结果未知、迟到结果、任务重试必须沿用原账务关联和现有核对机制；不能以管理员或员工变更来重新确定退款对象。
- 平台毛利 = 已确认的平台服务收入 - 对应口径的已核实成本；预收充值、赠送积分、退款、待确认收入、未知成本分别展示。禁止用充值金额或扣除积分直接冒充收入或实际采购成本。历史收入凭证保持只追加。
- 管理员额度配置不能凭空生成公司积分；平台调账遵循原因、二次确认、幂等、追加流水及审计。公司停用后仍须处理已接受任务的结算。

## 9. API、Worker、文件与安全策略

建议接口契约（非当前已存在接口；最终 method/path 在 B00/B02 评审锁定）：

| 接口 | 权限/范围 |
|---|---|
| POST /api/platform/tenants | 超管；创建公司、主管理员、钱包绑定及授权 |
| GET/PATCH /api/platform/tenants/{tenant_id} | 超管；平台可见信息及明确状态变更 |
| POST /api/platform/tenants/{tenant_id}/replace-admin | 超管；事务内替换主管理员及撤销旧会话 |
| GET/PUT /api/platform/providers/{provider} | 超管；脱敏读、加密写、审计；不提供原文读取 |
| GET/POST /api/platform/plans | 超管；套餐及版本 |
| GET /api/platform/costs | 超管；真实成本和未知状态 |
| GET /api/tenant/profile | 当前公司主管理员或员工的安全资料范围 |
| GET/PUT /api/tenant/branding | 本公司管理员修改；员工安全读取 |
| GET/POST /api/tenant/employees | 本公司主管理员；员工创建 |
| PATCH /api/tenant/employees/{user_id} | 本公司主管理员；停用、改名、授权及额度的独立写操作 |
| GET /api/tenant/projects、/works、/usage、/transactions | 公司主管理员，仅本公司，输出脱敏；员工使用原个人 API |
| GET /api/tenant/wallet | 本公司主管理员；员工仅必要可用额度及个人消费 |
| POST /api/tenant/recharge-orders | 公司主管理员；复用现有支付与订单链 |
| 公共品牌查询（待定） | 只返回非敏感白名单品牌字段；slug 非凭证，登录后用真实成员租户校正 |

其它通道：Worker 按可信数据库任务重新建立租户上下文，队列消息 tenant_id 只用作一致性校验；全局调度只能获取最少认领信息，再以该任务租户执行。API Token 必须绑定租户、创建者、作用域和生命周期，禁止通过 Token 绕过员工权限。COS 对象路径建议按 tenant_id 分类，新旧资源支持可信映射；存储对象私有，预签名短有效期，签发前检查租户/资源权限。已签发直连预签名 URL 通常在到期前仍有效，若要求即时撤销则经受控代理下载或另行设计撤销机制，不能承诺 COS 直链即时失效。上传完成、归档、缩略图、缓存、共享去重和下载路径同样验证；不能把哈希、随机 ID 或路径前缀视为授权。

# 第三篇　现有代码映射与工程改造

## 10. 已核实的核心实现与复用方向

| 文件（相对仓库根目录） | 当前依据/差异 | 实施方向 |
|---|---|---|
| server/app/auth.py | Role = employee/admin/auditor/customer | 保留认证基础，增加服务端成员及身份解析，禁止字符串简单替换造成提权 |
| server/app/admin_permissions.py | 运营/财务/内容模板；读权限未完全服务端化 | 替换为平台超管与公司管理员固定身份、按能力和数据范围门禁 |
| server/app/admin_auth_routes.py | 独立管理员 Cookie/CSRF 与模板加载 | 平台和租户管理身份分流；每次请求检查当前授权 |
| server/app/admin_team_routes.py | 超管管理 admin/auditor 团队 | 复用账号生命周期、最后超管保护与审计，改为公司主管理员开通/替换 |
| server/app/customer_auth_routes.py | 客户注册、密码登录、主子账号 | 租户成员注册/登录，历史登录兼容；禁止自行创建未授权公司 |
| server/app/customer_fence.py、customer_session_routes.py | Session/Epoch 事务内二次校验 | 合并可信租户上下文，保留会话撤销语义 |
| server/app/customer_sub_account_routes.py | 主账号与 SUB_ADMIN 管理子账号 | 主管理员员工管理；取消 SUB_ADMIN 管理权限 |
| server/app/sub_account_permissions.py | 13 项业务键、2 项系统开关；无行全开 | 显式新授权、套餐交集、旧权限转换 |
| server/app/sub_account_quota.py | 月度额度 | 保留员工月度占用，结合公司额度 |
| server/app/usage_billing.py | resolve_wallet_owner 以 parent_user_id 查主账号钱包；accept_operation 保留 actor | 租户钱包真源；原账本、价格、幂等、资金锁复用 |
| server/app/recharge_routes.py、wallet_routes.py、billing_routes.py | 充值、钱包、账单 | 公司钱包、员工明细、平台结算分流 |
| server/app/permissions.py、rbac_routes.py | 项目/资源归属 | 租户 + 员工/共享资源许可；处理旧 admin/auditor 全局逻辑 |
| server/app/media_routes.py | 上传、下载和签名 | 租户一致性、授权签发及缓存隔离 |
| server/app/settings_routes.py、settings.py、control_routes.py | 技术和业务设置混合入口 | 平台技术密钥专属；公司只读安全报价及权益 |
| server/app/admin_dashboard_routes.py | 平台聚合 | 平台全局口径与公司本租户聚合分开 |
| client/src/AdminApp.tsx、api.admin.ts | 管理端入口及管理 API | 平台/公司两种管理 shell，同一管理构建；数据源分离 |
| client/src/RootApp.tsx、customer/CustomerWorkspace.tsx、studio/StudioWorkspace.tsx、api.ts | 客户入口/工作台 | 保留现有创作；增加成员、品牌、权益、错误状态 |
| client/src/admin/ui/permissions.tsx | 前端权限 provider 旧 fallback | 明确身份与权限，缺失权限默认拒绝；服务器最终裁决 |

代码文件路径以本次及既往读取证据为基础；完整引用及当前调用关系在 B00 由本地 checkout 扫描确认。新文件名是建议，不是已经存在的文件。优先扩展现有公共授权、账务与数据访问组件，避免再造第二套事务和权限系统。

## 11. 数据库迁移与发布策略

1. B00 获取实际可部署基准 SHA、Alembic head、受支持历史版本、当前生产 schema 只读脱敏目录和备份。核对代码目录与实际环境差异，建立映射与冲突清单；禁止对真实数据猜测租户。
2. Expand：追加迁移，新增租户及成员、可空归属字段/绑定、必要索引；兼容旧版本，先不强制 RLS/NOT NULL，不开放跨公司新功能。已发布迁移内容与指纹不改。
3. Backfill：逐租户批次、幂等、可重跑；核对原主账号是否为公司、个人、测试或平台身份；对未知/孤儿/冲突数据隔离冻结，提供人工确认清单。原始金额和会计流水不改写。
4. Dual compatibility：按实际旧写入行为选择兼容写、数据库约束或受控切换窗口；保持唯一账本；对新旧读写做一致性验证；历史资源及订单关联不丢失。
5. Verify：隔离环境从空库、当前 head、受支持历史 head 迁移到目标 head；按表校验总行数、归属、同租户外键、缺失值、账务、任务状态、签名及缓存。更新结构目录、counts/digest 和迁移清单，禁止为绿 CI 随意篡改冻结断言。
6. Enforce：待所有相关 API、Worker、回调、文件、旧客户端和导出路径改造通过后，分阶段启用 NOT NULL、复合 FK、RLS、权限撤销；仅经过评审的明确全局行例外。
7. Contract：确认兼容窗口结束、旧客户端不再依赖、真实数据无冲突后，关闭旧角色模板与废弃接口；历史列/凭证/审计若仍被引用先保留。删除表/列单独评审。
8. 发布：先备份和演练恢复，暂停新高风险业务写入（如必要）、处理/记录在途任务，原子切换构建与配置。不可逆账务迁移采用向前修复或经验证的备份恢复，不盲目 downgrade；生产执行需要单独授权。

# 第四篇　实施路线、开发任务与 PR

## 12. 总体顺序与门禁

```mermaid
flowchart TD
    B00[基线全量核销] --> B01[租户基础与隔离]
    B01 --> B02[身份与授权]
    B02 --> B03[品牌]
    B02 --> B04[平台API]
    B02 --> B05[套餐与公司状态]
    B04 --> B06[公司钱包与成本]
    B05 --> B06
    B01 --> B07[业务资源与异步通道]
    B02 --> B07
    B06 --> B07
    B03 --> B08[双后台与员工UI]
    B04 --> B08
    B05 --> B08
    B07 --> B08
    B08 --> B09[迁移切换 验收 发布]
```

B00 为正式开发前 P0 门禁；B01 的 RLS 先在隔离测试库验证，生产强制阶段须等所有读写通道完成。B03/B04/B05 在身份基线后可独立开发；同一表或文件冲突时串行。B07 未完成不能对第二家公司开放真实业务。B08 UI 可提前做无生产依赖的原型，不可提前开放权限。B09 完成前禁止宣称白标多租户正式上线。

## 13. 子任务执行卡（每条独立分支、开发、专项评审、PR、CI、验收；编号不是 GitHub PR 号）

通用步骤：确认前置门禁及当前 SHA → 阅读现有调用关系及开源复用评估 → 写失败用例/合同 → 最小改动 → 单元及真实隔离 PostgreSQL 集成/前端回归 → 独立评审 → PR 与 CI → 合并后主分支验证 → 删除已合并分支。数据库、账务和权限专项必须有独立评审，禁止仅以截图或 mock 判定通过。

| ID / 优先级 | 前置 | 具体文件、表、接口/页面及执行步骤 | 独立验收 / 交付证据 |
|---|---|---|---|
| B00-01 P0 | 无 | checkout 远端 SHA；生成 146 表的真实 DDL、FK、索引、触发器、RLS 及 SQL 读写映射；比对 HEAD_TABLE_NAMES 与隔离 PG 目录；输出每表归属和回填规则。 | 146/146（或更新后实际 N/N）唯一核销；未知关系明确，不得猜测；记录差异和环境。 |
| B00-02 P0 | B00-01 可并行 | 扫描 server/app/main.py 82 router，使用 FastAPI 实际 app.routes 递归展开及 AST 校对；记录 method/path/handler/依赖/SQL/资源/权限/测试；含 health、metrics、回调及额外路由。 | 全路由无漏项/重复；未分类 CI 失败；批准平台/租户/公开例外。 |
| B00-03 P0 | 无 | 扫描 client 两个入口、AdminApp 23 Tab、RootApp/StudioWorkspace、组件与 API 函数依赖、生成类型及构建脚本；核实废弃入口。 | 页面及引用图全部核销；保留/复用/替换/退役表；组件实际文件名可追踪。 |
| B00-04 P0 | B00-01/02/03 | 盘点历史主子账号、管理员模板、钱包、在途任务、对象存储及兼容版本；仅隔离副本或只读授权数据；形成身份/租户映射与余额/流水基线，评估开源许可证和复用。 | 不明归属隔离清单、对账基线、兼容矩阵及评审签字；四项 B00 全关才进入开发。 |
| TENANT-001 P0 | B00 | B01：新增 Alembic 迁移、tenants/memberships；在 auth.py 及建议 tenant_context.py/tenant_permissions.py 建唯一服务端上下文；新数据约束与老版本兼容。 | 空库/旧库升级通过；一用户一有效租户、一公司一主管理员约束；无授权不能建立上下文。 |
| TENANT-002 P0 | 001 | B01：db_pg.py、db_portable.py、customer_fence.py 和实际连接池；建立事务级租户设置及 RLS 试点（项目/成员）；分离 DB 角色。 | A/B 交叉读写、无上下文、回滚和池复用测试全部拒绝；普通 DB 角色不能绕过；记录适用表策略。 |
| TENANT-003 P0 | 001/002 | B01：更新 test_postgres_migrations.py、test_cw056_supported_head_matrix.py、test_cw059_rbac_pg_matrix.py；新增租户安全矩阵、迁移测试及指纹证据。 | 在真实隔离 PG 上通过；新增未分类表/路由门禁，历史冻结文件不改。 |
| TENANT-004 P0 | 001–003 | B02：admin_auth_routes.py、admin_permissions.py、auth.py、control_auth.py、permissions.py；三级身份、服务端拒绝默认及旧模板兼容映射；收敛登录响应。 | 平台/公司/员工身份互斥；旧 auditor/finance/content 不自动提权；缺失身份或租户拒绝。 |
| TENANT-005 P0 | 004 | B02：admin_team_routes.py、admin_auth_routes.py、建议 tenant_routes.py；创建/启停公司与唯一主管理员、替换与恢复；事务内关联成员。 | 并发两次开户不重复；替换管理员旧权限失效，钱包不变；最后平台超管保护。 |
| TENANT-006 P0 | 004/005 | B02：customer_auth_routes.py、customer_sub_account_routes.py、customer_fence.py、sub_account_permissions.py、sub_account_quota.py、api_key_routes.py；员工开户/停用/改密/授权，移除 SUB_ADMIN 管理权。 | 新员工默认最小权限；员工不能开户或升级；公司 A 不能管理 B 员工；旧会话和 Token 失效。 |
| TENANT-007 P1 | 005 | B03：新增 tenant_branding 表及品牌 API（或扩展受控配置），复用 media 安全上传；公司 slug 仅公开品牌定位；脱敏。 | 两公司品牌隔离，上传校验和恶意 SVG/路径拒绝；默认品牌回退，无跨租户更新。 |
| TENANT-008 P1 | 007 | B03：RootApp.tsx、LoginPage.tsx、CustomerWelcomePage.tsx、CustomerWorkspace.tsx、AdminApp.tsx；共享主题加载及白名单；清理账号切换缓存。 | A/B 登录、刷新、退出、重新登录主题一致；无上一公司品牌/数据残留；独立构建仍通过。 |
| TENANT-009 P0 | 004 | B04：settings_routes.py、settings.py、account_admin_routes.py、control_routes.py、admin_runtime_routes.py、billing_routes.py；API/支付/COS/队列技术配置划归平台。 | 公司管理员和员工调用旧/新平台配置接口均拒绝；平台可配置并受控测试。 |
| TENANT-010 P0 | 009 | B04：密钥加密、轮换、遮蔽、日志脱敏；系统配置页面复用 SystemSettingsPage.tsx 及 SettingsPanel；审核既有 secret reveal 路径。 | 原文不进入租户响应、日志和客户端构建；读取、写入、导出均受权限限制；不泄露凭证。 |
| TENANT-011 P1 | 005/009 | B05：recharge_package_routes.py、software_licenses.py、admin_software_licenses.py、customer_pricing_routes.py；复用原套餐与授权，增加租户订阅、版本快照和权益。 | 到期、续费、套餐变化及历史价格快照正确；员工授权不能超过公司套餐。 |
| TENANT-012 P0 | 011/006 | B05：activation_code_routes.py、customer_auth_routes.py、customer_fence.py、admin_customer_routes.py；旧激活授权迁移、公司状态及统一准入。 | 停用阻断新任务/Token/会话；已接受任务继续受控结算；恢复不复活旧凭证。 |
| TENANT-013 P0 | 005/006/011 | B06：usage_billing.py、wallet_routes.py、recharge_routes.py、payment_routes.py、sub_account_quota.py、internal_billing.py；稳定租户钱包绑定、单账本、原钱包兼容键、actor、订单及退款归属。 | 真实 PG 并发预扣不超额、重复回调不重复入账、跨月退款正确、换管理员不换钱包；历史余额/流水对平。 |
| TENANT-014 P0 | 009/013 | B06：billing_routes.py、billing_meter.py、operation_costs.py（若实际存在则扩展，B00 核实）、billing_reports.py、admin_dashboard_routes.py；成本、售价、现金、收入分口径；保留收入凭证。 | 每笔成本关联租户/任务/操作；未知成本不伪造；平台及公司报表一致，租户不见采购秘密。 |
| TENANT-015 P0 | 002/004/013 | B07：rbac_routes.py、permissions.py、generation_routes.py、analysis_routes.py、replica_pipeline_routes.py、replica_prompt_routes.py、first_frame_routes.py、source_frame_routes.py、studio_routes.py、material_routes.py；逐任务/资源父链校验。 | A/B 项目、列表、详情、分镜、任务、重试/取消/删除均隔离；原短长视频复刻正常。 |
| TENANT-016 P0 | 015 | B07：oral_routes.py、character_*、simple_character_routes.py、publish_routes.py、publish_browser_routes.py、publish_record_routes.py、account_diagnosis_routes.py、viral_*、training_material_routes.py、announcement_routes.py；用户/公共/私有范围与肖像声音授权。 | 人物、声音、发布账号、作品、诊断、链接导入、公共素材均通过租户及资源授权；个人导入不被全局上架。 |
| TENANT-017 P0 | 015/016 | B07：media_routes.py、storage 适配、实际 Worker、api_key_routes.py、支付回调、导出、缓存/去重及重试链；逐 handler 启用 RLS 保护。 | API Token、Worker、回调、COS 下载、导出全部通过交叉租户测试；受保护路径缺失上下文拒绝；在途任务与原退款不漂移。 |
| TENANT-018 P1 | 007/009/010/011/014/017 | B08：AdminApp.tsx、admin-main.tsx、api.admin.ts、admin 下现有组件；平台控制台壳、租户开户与配置、平台经营/安全。 | 平台导航/后端权限一致；只展示必要平台数据；关键 KPI 真实，支持访问受控。 |
| TENANT-019 P1 | 006/008/013/016/017 | B08：公司管理壳（建议 CompanyAdminApp.tsx）、EmployeeManagement、公司品牌/钱包/作品/用量页面；复用现有列表及生成组件、公司 API adapter。 | 公司管理员可看本公司全员业务，操作授权独立；公司不见平台 API、成本；员工保持原工作台。 |
| TENANT-020 P0 | 001–019 | B09：分批迁移、历史对账、旧角色与兼容接口退役、完整 CI、部署及回滚演练；更新 migrations/manifest、构建验证、部署脚本、文档与证据。 | V01–V10 全过，生产迁移前单独授权，旧数据无丢失/错账；主分支 CI 全绿且演练通过。 |

建议新文件（只在必要且无等价模块时）：server/app/tenant_context.py、tenant_permissions.py、tenant_routes.py、tenant_branding_routes.py；client/src/platform/PlatformAdminApp.tsx、client/src/company/CompanyAdminApp.tsx、共享品牌 provider。公司套餐/成本/钱包不强制新增独立 service/table。B00 确认实际调用和命名后提交变更清单；禁止按文件名猜测创建同名功能。

## 14. 测试与专项评审

沿用既有真实 PostgreSQL 测试基础：test_cw027_admin_permission_matrix.py、test_cw059_rbac_pg_matrix.py、test_customer_fencing.py、test_sub_account_permissions.py、test_customer_sub_account_self_service.py、test_cw029_billing_pg_matrix.py、test_cw030_worker_pg_matrix.py、test_postgres_migrations.py、test_cw056_supported_head_matrix.py（具体文件与基线一致性在 B00 验证）。按需要新增 test_tenant_roles.py、test_tenant_rls.py、test_tenant_billing.py、test_tenant_migration.py、test_tenant_worker.py、test_tenant_api_keys.py、test_tenant_files.py；真实 PG 测试使用独立数据库、不得指向生产。

每 PR 评审文件：差异、数据库 migration、接口契约、角色/租户矩阵、前后端行为、账务不变量、实际运行结果及遗留风险。评审员独立于实现者；发现 P0/P1 阻断合并。文档/代码变更后检查主分支 CI；不要伪造测试通过，不把跳过、仅静态检查当真实 PostgreSQL 通过。

# 第五篇　验收、迁移与发布

## 15. 可执行验收清单

测试主体：平台超管 P、公司 A 管理员 AA、员工 A1/A2、公司 B 管理员 BB、员工 B1；准备各自项目、视频、人物、声音、发布账号、任务、账单及明确公共素材。下列为目标验收项，全部初始未勾选。

### V01 租户基础与数据库
- [ ] 创建公司和唯一主管理员原子完成；失败回滚；并发创建第二主管理员拒绝。
- [ ] 一用户一有效租户；管理员替换不转移资源及钱包。
- [ ] 所有受保护表有明确归属/策略；RLS 缺失上下文拒绝，连接池提交/回滚后无租户残留。
- [ ] 复合 FK 或等效约束防止跨公司父子关系；平台数据库角色与租户业务角色分离。
- [ ] B00 三附件实际逐表/逐路由/逐组件核销归档。

### V02 身份与权限
- [ ] 平台开通公司管理员；AA 创建、停用、改密本公司员工，不能管理 B 公司或其他主管理员。
- [ ] 员工不能开户、变更角色、增额或调用平台 API；旧财务、内容、审计及 SUB_ADMIN 无独立提权路径。
- [ ] 新员工未授权拒绝；旧权限迁移有显式记录；免费功能也受功能授权限制。
- [ ] 停用或移除用户后 Session/Token 失效；恢复不复活旧凭证；权限变更被当前请求/后续请求按契约核验。
- [ ] 高风险后台写入具备角色、CSRF、幂等、原因、审计；超级管理员最后账号保护。

### V03 跨租户资源隔离
- [ ] A/B 之间项目列表、详情、搜索、聚合、任务、人物、声音、素材、作品、发布、诊断、消息、导出均无交叉数据。
- [ ] 修改请求中的资源/租户标识仍拒绝；未知与无权对象使用统一不泄露存在性的响应。
- [ ] 公司管理员可见本公司全员数据；员工默认只见本人或显式共享资源。
- [ ] 关联素材、人物、声音和发布账号不能跨公司引用；读取授权不等于使用授权。
- [ ] API Token、Worker、支付回调、预签名、对象缓存、批量/导出和历史恢复全部经过同一隔离边界。

### V04 品牌
- [ ] 两家使用不同 Logo、名称、品牌色和登录信息；入口识别不泄露公司敏感数据。
- [ ] A 不得修改 B 品牌；退出或换账号不保留之前公司数据；上传格式、大小和安全校验通过。
- [ ] 管理与客户构建制品分离；白标不要求独立域名或独立部署。

### V05 平台 API 与密钥
- [ ] 仅超管可配置供应商、支付、COS、模型成本与技术参数；旧接口不构成旁路。
- [ ] 管理员/员工不能获取上游密钥原文；配置、日志、导出与构建无敏感值。
- [ ] 供应商故障、限流、密钥轮换保留安全及审计；不泄露其他公司请求内容。

### V06 套餐、积分与账务
- [ ] 公司套餐权益和到期策略正确，员工权限不得超过套餐。
- [ ] 公司钱包唯一；并发预扣不负余额、不突破月额度；员工消费独立追踪。
- [ ] 充值/重复支付回调/退款/取消/重试/不确定提交/跨月释放保持幂等及原始归属。
- [ ] 历史钱包可用和预留积分、批次资金、原流水和退款逐项对平。
- [ ] 平台真实成本、销售积分、现金收入、已确认收入分别核算；未知成本保留未知；公司无采购价权限。

### V07 原业务回归
- [ ] 原 AI 视频创作、≤30 秒自动复刻、长视频拆解/复刻提示词或分镜及口播链路按实际现有合同正常。
- [ ] 人物五视图、首帧、分身、声音克隆、数字人口播、授权与有效期正常。
- [ ] 上传链接、私有导入、平台公共爆款、素材、作品/合集、发布及失败恢复正常。
- [ ] 账号诊断、消息、公告、培训、任务记录、下载及历史数据正常；原已关闭功能不被擅自重新开启。

### V08 UI
- [ ] 超管平台控制台仅显示平台模块；公司后台展示本公司品牌、员工、作品、消费；员工保持个人创作工作台。
- [ ] 深链、刷新、退出、切换账号、错误/空态、权限变化正确；前端菜单隐藏不替代后端控制。
- [ ] 页面数据单位、日期、统计口径、功能入口与后端合同一致；概念图假数据不得直接上线。

### V09 历史数据与迁移
- [ ] 真实隔离 PostgreSQL 空库与受支持旧 head 升级一致；已发布迁移内容冻结。
- [ ] 历史账号归属人工核准；未确认/孤儿记录隔离，禁止猜测。
- [ ] 资源、任务、钱包、支付、账务、授权、审计关联完整；计数和金额核对有差异报告。
- [ ] 启用 RLS/约束前完成兼容验证；旧客户端兼容/退役窗口及回滚限制明确。

### V10 发布与交付
- [ ] 每任务独立分支、评审、CI、合并和主分支验证；P0/P1 无未关闭问题。
- [ ] 后端、Worker、管理和客户构建、Tauri 相关原回归通过；路由/表/页面清单可机器核对。
- [ ] 完成备份及恢复演练、在途任务处理、配置回退、发布前预检与发布后对账。
- [ ] 生产发布另行批准；禁止仅因为 PR 合并即认定生产部署成功。

## 16. 回滚与 No-Go

- 不满足跨租户隔离、余额/流水对平、已签发授权处置或关键业务回归，禁止启用第二家公司及生产切换。
- 回滚优先保留 Expand 阶段的兼容结构并回退应用/功能开关；已写新账务时，不能直接降级破坏账本；恢复需经过隔离演练并考虑备份后增量数据。
- 任何恢复/清理脚本不得删除主分支、已发布迁移、历史账务、审计、原始凭证或未知归属资源；已合并的独立开发分支才可清理。
- 生产数据库、支付、供应商配置、部署及用户迁移不是本次文档提交的授权范围。

# 第六篇　三项核销附件（同一文档）

## 附件 A — 146 张数据库表的精确目录与目标分类

来源：[冻结目录](https://github.com/phlong026/xiangshu-video-replica/blob/c0a20bbd3d5b3cfd2c4508c41200a3ebf35fde23/server/tests/test_cw056_supported_head_matrix.py)；该文件在本次基准读取的 blob 为 281d3345dceef725159709e62722580de5b95496。程序提取 146/146、重复 0、分类缺漏 0。下表分类与归属原则属于待评审目标设计，不是逐 DDL 核销结果。

- P：平台控制面 / 配置。平台专属身份；不得返回秘密或下放全局写权限。
- I：身份 / 成员 / 凭证。由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立。
- A：软件授权 / 商业权益。平台发放，具体交付及使用关联租户；不得自动合并历史个人账号。
- T：项目 / 创作 / 任务。以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属。
- H：人物 / 数字人 / 声音。按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用。
- U：员工个人状态 / 发布。本人归属及公司管理员授权只读范围；发布凭证不得返回管理员。
- F：资金 / 账务事实。按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权。
- M：公共与私有混合资源。识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏。
- V：平台采集 / 搜索。平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行。
- O：运营支持 / 观测 / 审计。平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕。
- S：数据库元数据。平台维护；不对业务用户授权；遵循 Alembic 发布冻结门禁。

| 核销号 | 实际表名 | 初步分类 | 建议归属与处理 | 状态 |
|---|---|---|---|---|
| A-001 | `account_diagnosis_free_grants` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-002 | `account_diagnosis_reports` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-003 | `activation_code_activations` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-004 | `activation_code_batches` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-005 | `activation_code_deliveries` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-006 | `activation_code_events` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-007 | `activation_code_exports` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-008 | `activation_codes` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-009 | `admin_adjustment_operation_keys` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-010 | `admin_adjustment_operations` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-011 | `admin_adjustments` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-012 | `admin_device_events` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-013 | `admin_password_credentials` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-014 | `admin_refund_allocations` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-015 | `admin_role_templates` | P | 迁移后不再参与新身份授权；保留历史依赖，最终追加迁移退役。 | 待 DDL/SQL 核销 |
| A-016 | `admin_sessions` | I | 区分平台控制台与公司后台的会话上下文；避免旧权限模板兜底放行。 | 待 DDL/SQL 核销 |
| A-017 | `admin_write_idempotency` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-018 | `alembic_version` | S | 禁止作为业务表改造；迁移版本链单头且已发布文件不改。 | 待 DDL/SQL 核销 |
| A-019 | `alert_deliveries` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-020 | `alert_notify_dedup` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-021 | `alert_settings` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-022 | `analysis_task_attempts` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-023 | `analysis_tasks` | T | 按项目和源素材一致性核对；取消不跨公司。 | 待 DDL/SQL 核销 |
| A-024 | `announcement_reads` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-025 | `announcements` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-026 | `assets` | T | 按项目、业务任务、创建者或明确公共范围归属；无项目素材及多来源冲突单独核验。 | 待 DDL/SQL 核销 |
| A-027 | `audit_logs` | O | 保留真实 actor、tenant_id（适用时）、请求 ID、动作、原因及脱敏差异；不可删除历史。 | 待 DDL/SQL 核销 |
| A-028 | `billing_attempts` | F | 由 billing_operation 继承；保留失败、重试及不确定提交证据。 | 待 DDL/SQL 核销 |
| A-029 | `billing_credit_lots` | F | 从原钱包或充值来源继承；保留剩余批次额度和资金分配。 | 待 DDL/SQL 核销 |
| A-030 | `billing_evidence` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-031 | `billing_operations` | F | 保存实际 actor、租户、冻结的钱包与价格快照；提交后不随成员变动重新解析归属。 | 待 DDL/SQL 核销 |
| A-032 | `billing_reconciliation_items` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-033 | `billing_revenue_confirmations` | F | 保持只追加凭证，沿订单或核对对象关联租户；充值现金收入不等于已确认服务收入。 | 待 DDL/SQL 核销 |
| A-034 | `billing_review_cases` | F | 按核对对象/订单或操作归属；平台核对，不让公司改平台成本。 | 待 DDL/SQL 核销 |
| A-035 | `billing_tariffs` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-036 | `character_asset_reviews` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-037 | `character_assets` | H | 经 version 父链继承，并核对 asset 所属范围。 | 待 DDL/SQL 核销 |
| A-038 | `character_generation_tasks` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-039 | `character_personas` | H | 经 identity 父链继承；禁止跨租户引用。 | 待 DDL/SQL 核销 |
| A-040 | `character_reference_selections` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-041 | `character_sheet_task_requests` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-042 | `character_sheet_tasks` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-043 | `character_versions` | H | 经 persona 父链继承；发布状态和授权仍需检查。 | 待 DDL/SQL 核销 |
| A-044 | `characters` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-045 | `content_objects` | M | 核实已有 scope、owner、去重键和引用计数；公司私有内容禁止跨公司共享及存在性泄漏。 | 待 DDL/SQL 核销 |
| A-046 | `customer_annotations` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-047 | `customer_api_keys` | I | 绑定创建者和租户，按当前成员、套餐、员工授权重新校验；停用撤销。 | 待 DDL/SQL 核销 |
| A-048 | `customer_authorization_evidence` | O | 保留原摘要证据，不向客户暴露其他租户标识；补租户安全证据。 | 待 DDL/SQL 核销 |
| A-049 | `customer_batch_visibility` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-050 | `customer_credit_pricing` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-051 | `customer_devices` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-052 | `customer_discounts` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-053 | `customer_email_codes` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-054 | `customer_fencing_write_evidence` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-055 | `customer_idempotency_envelopes` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-056 | `customer_oral_task_visibility` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-057 | `customer_session_events` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-058 | `customer_session_state` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-059 | `customer_unit_prices` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-060 | `daily_external_prices` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-061 | `device_pairing_requests` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-062 | `display_settings` | M | 平台默认与公司品牌分离；公司仅覆盖白名单字段。 | 待 DDL/SQL 核销 |
| A-063 | `external_call_logs` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-064 | `external_call_observations` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-065 | `external_call_response_pending` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-066 | `first_frame_tasks` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-067 | `generation_batches` | T | 按 project_id、created_by_user_id 双向核对；写入时冻结租户及付费主体。 | 待 DDL/SQL 核销 |
| A-068 | `generation_record_history_coverage` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-069 | `generation_record_status_events` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-070 | `generation_task_operations` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-071 | `generation_tasks` | T | 继承 batch_id；任务认领、重试、取消、归档、结算均验证一致性。 | 待 DDL/SQL 核销 |
| A-072 | `h3_provider_accounts` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-073 | `h3_provider_task_accounts` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-074 | `internal_access_tokens` | I | 由服务端会话或成员绑定确定租户；凭证禁止跨公司访问；平台身份独立 | 待 DDL/SQL 核销 |
| A-075 | `legacy_credit_policy` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-076 | `operation_cost_rates` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-077 | `operation_cost_records` | F | 实际外部调用成本按服务、模型、原任务/操作及租户归集；未知成本保留未知。 | 待 DDL/SQL 核销 |
| A-078 | `ops_alert_state` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-079 | `oral_avatars` | H | 根据实际所有权列核实；企业查看不等于允许合成。 | 待 DDL/SQL 核销 |
| A-080 | `oral_billing_reconciliation_operations` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-081 | `oral_consents` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-082 | `oral_tasks` | H | 按 owner_user_id 及分身、声音、授权关联核验。 | 待 DDL/SQL 核销 |
| A-083 | `oral_voices` | H | 根据实际所有权列核实；必须保留声音授权约束。 | 待 DDL/SQL 核销 |
| A-084 | `person_identities` | H | 按 owner_user_id 映射；头像、授权、有效期、归档保持原约束。 | 待 DDL/SQL 核销 |
| A-085 | `project_main_characters` | H | 按身份或任务归属；读权限不替代肖像、声音使用授权；凭证不可跨租户复用 | 待 DDL/SQL 核销 |
| A-086 | `projects` | T | 按 owner_user_id 的已确认成员回填；固化 tenant_id，项目及员工所有权分别校验。 | 待 DDL/SQL 核销 |
| A-087 | `prompt_optimization_receipts` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-088 | `provider_runtime_state` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-089 | `provider_settings` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-090 | `publish_accounts` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-091 | `publish_browser_accounts` | U | 按实际账号拥有者映射；浏览器 Cookie 等秘密不向公司管理员明文暴露。 | 待 DDL/SQL 核销 |
| A-092 | `publish_browser_logins` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-093 | `publish_records` | U | 核对用户、账号及视频/封面关联同租户；发布动作需单独授权。 | 待 DDL/SQL 核销 |
| A-094 | `replica_pipeline_submit_intents` | T | 继承流水线，幂等及重放不得跨租户。 | 待 DDL/SQL 核销 |
| A-095 | `replica_pipeline_tasks` | T | 按项目/真实提交者归属，子任务、任务列表及历史恢复沿用同租户。 | 待 DDL/SQL 核销 |
| A-096 | `replica_prompt_tasks` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-097 | `recharge_orders` | F | 公司管理员发起公司充值；支付回调从可信订单反查租户、金额和钱包。 | 待 DDL/SQL 核销 |
| A-098 | `recharge_packages` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-099 | `refund_executions` | F | 由已确认退款/原订单关联租户，保持幂等及对账。 | 待 DDL/SQL 核销 |
| A-100 | `registration_bonus_settings` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-101 | `runtime_settings` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-102 | `script_from_audio_request_aliases` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-103 | `script_from_audio_tasks` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-104 | `script_rewrite_tasks` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-105 | `security_auth_failures` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-106 | `security_rate_limit_counters` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-107 | `software_licenses` | A | 平台发放，具体交付及使用关联租户；不得自动合并历史个人账号 | 待 DDL/SQL 核销 |
| A-108 | `source_frame_tasks` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-109 | `studio_drafts` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-110 | `studio_material_preferences` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-111 | `studio_notification_preferences` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-112 | `training_materials` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-113 | `studio_saved_scripts` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-114 | `sub_account_permissions` | I | 保留现有业务键及两项系统开关；迁移旧无限制语义为显式授予，新员工默认拒绝。 | 待 DDL/SQL 核销 |
| A-115 | `sub_account_quotas` | I | 保留原月度占用口径；额度配置和并发预扣不得互相绕过。 | 待 DDL/SQL 核销 |
| A-116 | `support_tickets` | O | 平台全局安全控制；业务日志携带明确租户；公司仅看本公司脱敏业务信息，平台明细支持需授权留痕 | 待 DDL/SQL 核销 |
| A-117 | `task_diagnostic_refs` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-118 | `user_queue_cursors` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-119 | `users` | I | 保留用户 ID 和历史 FK；成员关系为新权威，平台超管与租户身份互斥；历史 parent_user_id / account_type 仅兼容迁移。 | 待 DDL/SQL 核销 |
| A-120 | `versions` | T | 由 project_id 继承；验证关联 asset_id 同租户。 | 待 DDL/SQL 核销 |
| A-121 | `video_compat_derivatives` | T | 以创建时固化的租户和资源父链为准；员工本人或显式授权，公司管理员本公司；任务重试与归档沿用原归属 | 待 DDL/SQL 核销 |
| A-122 | `viral_collection_batches` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-123 | `viral_collection_charges` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-124 | `viral_collection_members` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-125 | `viral_content_measurement_state` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-126 | `viral_content_sources` | M | 区分平台采集来源与用户导入关系，不能按名称推断全部公开。 | 待 DDL/SQL 核销 |
| A-127 | `viral_content_usage_events` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-128 | `viral_copy_upload_receipts` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-129 | `viral_fetch_state` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-130 | `viral_import_tasks` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-131 | `viral_keyword_runs` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-132 | `viral_link_resolution_receipts` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-133 | `viral_media_preparations` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-134 | `viral_platform_probes` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-135 | `viral_refresh_tasks` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-136 | `viral_runtime_controls` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-137 | `viral_script_cache` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-138 | `viral_search_discoveries` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-139 | `viral_search_events` | V | 平台采集配置及成本留平台；用户触发的私有搜索/导入/用量证据必须单独关联租户，核实是否有共享或混合行 | 待 DDL/SQL 核销 |
| A-140 | `viral_search_metrics_state` | P | 平台专属身份；不得返回秘密或下放全局写权限 | 待 DDL/SQL 核销 |
| A-141 | `viral_video_favorites` | U | 本人归属及公司管理员授权只读范围；发布凭证不得返回管理员 | 待 DDL/SQL 核销 |
| A-142 | `viral_video_visibility` | M | 识别明确的 PLATFORM_PUBLIC / TENANT_PRIVATE / USER_PRIVATE 范围，NULL 不等于公开；既有去重及私有访问链不得破坏 | 待 DDL/SQL 核销 |
| A-143 | `viral_videos` | M | 平台公共内容必须明确已上架；个人链接导入不得自动上架或泄漏给其他租户。 | 待 DDL/SQL 核销 |
| A-144 | `wallet_credit_conversions` | F | 按原始钱包、订单、操作和任务映射租户；保留真实 actor 与历史价格快照、幂等和追加式凭证；平台调账单独授权 | 待 DDL/SQL 核销 |
| A-145 | `wallet_transactions` | F | 按钱包/订单/原始消费操作回填，保留 actor_user_id、流水顺序与原金额；不得重写历史会计事实。 | 待 DDL/SQL 核销 |
| A-146 | `wallets` | F | 复用现有账本；新增唯一租户绑定，保留旧主账号 wallet ID 作为兼容键；更换公司管理员不更换钱包。 | 待 DDL/SQL 核销 |

B00-01 最终核销导出字段：table_name、实际列/类型/PK/FK、索引、触发器、读写文件与函数、当前数据归属、目标分类、tenant_id 直接或父链、RLS/例外、历史回填 SQL、冲突处理、测试编号、复核人及状态。目录证明不等于实际 schema；以独立 PG 的 information_schema/pg_catalog 对照真实目录并生成证据。旧讨论中未出现在真实目录的 customer_ops_params、account_migration_records 不作为实际表，不得擅自创建。

## 附件 B — 82 个路由模块精确目录与目标权限

来源：[main.py](https://github.com/phlong026/xiangshu-video-replica/blob/c0a20bbd3d5b3cfd2c4508c41200a3ebf35fde23/server/app/main.py)；blob 59362b8dc397014bd7066c54e7266c426d2cdf83。程序从 router import 提取 82 个不同模块；静态目录核验通过，不将 82 误作 HTTP 接口数量。

- P：平台专属。平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放。
- D：平台/公司分流。平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作。
- I：认证 / 账号。登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员。
- T：租户业务。公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行。
- F：公司钱包 / 支付。公司钱包只读与充值权限分离，员工消费按授权；支付通知独立验签且由订单反查租户。
- B：品牌展示。公开白名单仅展示非敏感品牌；认证后以服务端租户为准。

| 核销号 | 当前路由文件 | 分类 | 目标处理 | 状态 |
|---|---|---|---|---|
| B-001 | `server/app/account_admin_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-002 | `server/app/account_diagnosis_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-003 | `server/app/account_migration_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-004 | `server/app/activation_code_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-005 | `server/app/admin_account_diagnosis_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-006 | `server/app/admin_activation_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-007 | `server/app/admin_analysis_parse_stats_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-008 | `server/app/admin_audit_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-009 | `server/app/admin_auth_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-010 | `server/app/admin_billing_reconciliation_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-011 | `server/app/admin_customer_annotation_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-012 | `server/app/admin_customer_benefit_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-013 | `server/app/admin_customer_lifecycle_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-014 | `server/app/admin_customer_ops_params_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-015 | `server/app/admin_customer_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-016 | `server/app/admin_dashboard_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-017 | `server/app/admin_device_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-018 | `server/app/admin_first_frame_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-019 | `server/app/admin_generation_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-020 | `server/app/admin_publish_reconcile_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-021 | `server/app/admin_publish_stats_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-022 | `server/app/admin_refund_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-023 | `server/app/admin_runtime_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-024 | `server/app/admin_search_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-025 | `server/app/admin_session_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-026 | `server/app/admin_software_licenses.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-027 | `server/app/admin_support_ticket_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-028 | `server/app/admin_team_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-029 | `server/app/admin_uncertain_auto_reopen_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-030 | `server/app/admin_worker_observation_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-031 | `server/app/analysis_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-032 | `server/app/announcement_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-033 | `server/app/api_key_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-034 | `server/app/billing_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-035 | `server/app/billing_viral_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-036 | `server/app/character_generation_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-037 | `server/app/character_identity_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-038 | `server/app/character_reference_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-039 | `server/app/character_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-040 | `server/app/control_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-041 | `server/app/credit_conversion.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-042 | `server/app/customer_auth_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-043 | `server/app/customer_device_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-044 | `server/app/customer_email_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-045 | `server/app/customer_pricing_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-046 | `server/app/customer_security_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-047 | `server/app/customer_session_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-048 | `server/app/customer_sub_account_routes.py` | I | 登录或恢复例外白名单；其余必须使用正确身份、会话及成员关系；公司员工管理仅主管理员 | 待逐 method/path/依赖核销 |
| B-049 | `server/app/display_settings.py` | B | 公开白名单仅展示非敏感品牌；认证后以服务端租户为准 | 待逐 method/path/依赖核销 |
| B-050 | `server/app/export_controller.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-051 | `server/app/failure_rate_alerts.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-052 | `server/app/first_frame_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-053 | `server/app/generation_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-054 | `server/app/independent_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-055 | `server/app/material_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-056 | `server/app/media_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-057 | `server/app/oral_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-058 | `server/app/payment_routes.py` | F | 公司钱包只读与充值权限分离，员工消费按授权；支付通知独立验签且由订单反查租户 | 待逐 method/path/依赖核销 |
| B-059 | `server/app/prompt_optimizer_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-060 | `server/app/publish_browser_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-061 | `server/app/publish_record_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-062 | `server/app/publish_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-063 | `server/app/rbac_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-064 | `server/app/recharge_package_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-065 | `server/app/recharge_routes.py` | F | 公司钱包只读与充值权限分离，员工消费按授权；支付通知独立验签且由订单反查租户 | 待逐 method/path/依赖核销 |
| B-066 | `server/app/registration_bonus_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-067 | `server/app/replica_pipeline_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-068 | `server/app/replica_prompt_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-069 | `server/app/script_from_audio_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-070 | `server/app/settings_routes.py` | P | 平台超管；费用、密钥、授权、全局运维；对公司业务明细默认不开放 | 待逐 method/path/依赖核销 |
| B-071 | `server/app/simple_character_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-072 | `server/app/source_frame_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-073 | `server/app/studio_draft_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-074 | `server/app/studio_messages.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-075 | `server/app/studio_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-076 | `server/app/task_diagnostic_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-077 | `server/app/training_material_routes.py` | D | 平台统计或授权操作与公司本租户查询拆分；禁止直接复用全局接口，逐 handler 区分读写、导出和高风险动作 | 待逐 method/path/依赖核销 |
| B-078 | `server/app/viral_import_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-079 | `server/app/viral_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-080 | `server/app/viral_search_refresh_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-081 | `server/app/viral_search_routes.py` | T | 公司管理员本公司只读，业务执行须单独授权；员工本人或授权资源；所有任务、文件、功能和费用校验服务端执行 | 待逐 method/path/依赖核销 |
| B-082 | `server/app/wallet_routes.py` | F | 公司钱包只读与充值权限分离，员工消费按授权；支付通知独立验签且由订单反查租户 | 待逐 method/path/依赖核销 |

已知关键现有接口示例（来自既往逐路由静态读取；B00-02 必须在当前 SHA 重新提取后冻结）：

| 当前 method/path 示例 | 目标权限/动作 |
|---|---|
| POST /api/control/admin/session/password；GET/DELETE /api/control/admin/session | 管理身份分流、本人会话与恢复白名单 |
| GET/POST /api/control/team/members；PATCH /api/control/team/members/{user_id} | 平台开通及替换公司主管理员；取消旧模板入口 |
| GET/POST /api/customer/sub-accounts；PUT /api/customer/sub-accounts/{sub_account_id}/permissions；PUT .../{sub_account_id}/quota | 仅公司主管理员，本租户员工；禁止 SUB_ADMIN 授权 |
| GET /api/projects；PATCH/DELETE /api/projects/{project_id}（改名使用现有 /name 路径，精确方法以路由导出为准） | 项目范围、资源权限及在途任务保护 |
| POST /api/assets/{asset_id}/download-url；GET /api/assets/{asset_id} | 资源/租户/授权校验 |
| POST /api/projects/{project_id}/generation-batches；GET /api/generation-batches/{batch_id}；POST .../cancel | 功能/归属/计费原子校验 |
| GET /api/oral/voices；POST /api/oral/tasks；POST /api/oral/tasks/{task_id}/cancel | 声音许可、任务归属、原账务 |
| GET /api/studio/publish/browser/accounts；POST .../accounts/import | 租户及员工发布账号权限 |
| GET /api/studio/publish/records；POST .../{record_id}/retry | 发布历史及操作范围 |
| GET /api/customer/wallet；GET /api/customer/wallet/transactions | 公司余额与员工自身消费明细分层 |
| GET /api/control/wallet-transactions；GET /api/control/wallet-transactions.csv | 平台全局；公司改用本租户接口 |
| GET /api/control/dashboard/summary；GET /api/control/funds/summary | 平台聚合；公司另用本租户聚合 |
| PUT /api/admin/settings/providers/{provider}；POST .../secrets/{field}/reveal | 平台专属，评估并关闭不必要的明文返回 |
| POST /api/payments/wechat_native/notify；GET /api/payments/zpay/notify | 独立可信支付验证，从订单反查租户，不依赖浏览器会话 |
| GET /api/control/generation-records；GET /api/control/external-calls | 平台运维或专用脱敏本公司记录，不复用全局查询 |

B00-02 机器化接口清单字段：method、完整 path、router 文件、handler、实际依赖链、当前认证、目标身份、tenant_scope、resource_scope、operation（含 GET 导出、POST 只读查询/回调等）、feature/entitlement、调用表及 RLS、审计、幂等、测试编号、状态。使用应用真实路由（包括嵌套 router）而非仅正则扫描；保留 OpenAPI 与 AST 对照、非 schema 端点及回调清单。现有 CW-027 测试扩展为新增未分类路由失败。未核销的路由不能当作已安全。

## 附件 C — 前端页面/UI 映射与构建约束

本次复核 [AdminApp.tsx](https://github.com/phlong026/xiangshu-video-replica/blob/c0a20bbd3d5b3cfd2c4508c41200a3ebf35fde23/client/src/AdminApp.tsx)（blob abceee0e19cbf2b327ba216ae28b7d79512cdf88）、RootApp.tsx、admin-main.tsx。既往已核实独立管理构建：`client/src/admin-main.tsx` → `AdminApp.tsx`，`client/admin.html`、`client/vite.admin.config.ts` → dist-admin；客户入口 `client/src/main.tsx` → `RootApp.tsx` → `customer/CustomerWorkspace.tsx` → `studio/StudioWorkspace.tsx` → dist。保留物理制品分离，平台与公司后台在管理制品内按可信身份选择不同 shell，不把管理代码打进客户/Tauri 创作包。

| 当前 AdminTab | 现有主要组件（client/src/admin/） | 目标平台/公司/员工 | 处理 |
|---|---|---|---|
| overview | OverviewPage | 平台总览/公司工作台 | 复用统计卡与图表，独立数据接口 |
| analytics | AnalyticsPage | 平台经营/公司用量 | 成本与公司消费分口径 |
| costReview | AnalyticsPage 相关成本视图 | 平台 | 保留核对入口 |
| funds | FundsPage | 平台资金/公司钱包 | 拆分 Accounts、Orders、Adjustments、Refunds、Reconciliation 的权限；公司只查自身 |
| reports | ReportsPage | 平台报表/公司报表 | 分范围、脱敏导出 |
| customersMgmt | CustomerList、CustomerDetail | 平台公司管理/公司员工管理 | 复用列表基础；不得把软件用户当下游 CRM |
| softwareLicenses | SoftwareLicensesPage | 平台公司授权/公司套餐只读与购买 | 复用授权能力 |
| customerLifecycle | CustomerLifecyclePage | 平台公司生命周期/本公司员工使用概况 | 不下放全平台客户运营接口 |
| announcements | AnnouncementsPage | 平台公告/公司公告/员工读取 | 公开范围明确 |
| publishStats | PublishStatsPage | 平台聚合/公司发布统计 | 按现有开关和租户过滤 |
| supportTickets | SupportTicketsPage | 平台支持/公司工单 | 限定租户及支持授权 |
| sessions | DeviceManagement | 平台安全/公司员工设备 | 公司不见他租户设备 |
| generationRecords | GenerationRecordsPage | 平台运维/公司作品任务 | 公司只读与操作授权独立 |
| generationFailures | GenerationRecordsPage、FailureDiagnostics | 平台诊断/公司必要失败提示 | 脱敏，不泄露供应商凭证或他人信息 |
| workerObservations | WorkerObservationsPage | 平台 | 不下放全局队列细节 |
| accountDiagnosis | AdminAccountDiagnosisPage | 平台运维/公司诊断 | 本公司权限 |
| alerts | AdminAlertsSection | 平台告警 | 公司只展示与其有关的提示 |
| externalCalls | ExternalCallsPage | 平台 | 采购成本和请求细节不上公司界面 |
| viralAcquire | ViralAcquirePage | 平台公共内容运营 | 公司私有导入沿员工业务授权；不自动上架 |
| trainingMaterials | TrainingMaterialsPage | 平台公共/公司私有/员工读取 | 范围和下载权限明确 |
| auditCenter | AuditEventsPage | 平台全局/公司自身操作记录 | 取消审计员角色、保留审计功能 |
| team | TeamManagementSection | 平台主管理员开通/公司员工管理 | 取消旧模板选择；公司唯一管理员 |
| systemSettings | SystemSettingsPage | 平台技术与价格；公司品牌/安全设置 | 拆分并复用 SettingsPanel、H3AccountsManager、PaymentSettingsSection、BillingRatesManager、RechargePackageManager 等，所有 API 成本技术配置只平台 |

| 当前或建议文件 | 实施映射 |
|---|---|
| client/src/admin-main.tsx、client/vite.admin.config.ts、client/admin.html | 保持独立管理构建，身份分流与 deep link 保护 |
| client/src/RootApp.tsx、client/src/main.tsx | 保持独立员工入口、会话状态机及路由 |
| client/src/customer/LoginPage.tsx、CustomerWelcomePage.tsx、AccountAccessPage.tsx、CustomerWorkspace.tsx、useCustomerSession.ts（扩展名/引用以 B00 实际为准） | 白标登录、恢复和工作台身份/品牌状态 |
| client/src/studio/StudioWorkspace.tsx、studio/ContentPages.tsx、studio/CreationPages.tsx | 复用工作台和业务子页，按实际权限显示；B00 核实所有子组件 |
| client/src/api.ts、client/src/api.admin.ts、client/src/generated/api.ts | 新会话、品牌、租户 API 合同及 OpenAPI 生成；平台/公司 adapter 分离 |
| client/src/admin/ui/permissions.tsx、vocabulary.ts | 新身份及缺失权限默认拒绝，权限文本 |
| client/src/entryContract.test.ts、RootApp.test.tsx、AdminApp.test.tsx、scripts/verify_customer_bundle.mjs | 保持客户不含管理代码的构建边界、角色导航及缓存回归 |
| client/src/platform/PlatformAdminApp.tsx（建议新增） | 平台管理壳及租户/套餐/成本配置 |
| client/src/company/CompanyAdminApp.tsx（建议新增） | 公司管理壳及员工、品牌、用量、作品、账单 |
| .github/workflows/ci.yml、deploy/customer-git-rollout.sh | 核实实际构建、发布与回滚路径，维护双制品兼容及验证 |

B00-03 必须输出：入口、真实文件、组件名、导航 ID、父子依赖、API 函数/路径、后端 handler、数据范围、角色、保留/重构/废弃策略、验收用例、状态。未读取的子组件依赖不能标为已完成；不要创建不存在的 App.tsx 或重复员工工作台。

## 17. 最终交付记录模板

| 门禁 | 当前状态 | 关闭证据 |
|---|---|---|
| B00-01 表目录/DDL/SQL | 目录已复核，深度核销待完成 | 实际 PG 结构与逐表矩阵 |
| B00-02 路由/权限 | 82 模块目录已复核，逐方法待完成 | 全量 method/path/handler/依赖/测试矩阵 |
| B00-03 页面/组件 | 核心入口与23导航已复核，全量依赖待完成 | 页面-组件-API 映射及构建扫描 |
| B00-04 历史数据/开源复用 | 待完成 | 映射、对账、版本/许可证评估 |
| TENANT-001–020 | 未实施 | PR、评审、CI、合并 SHA、专项验收证据 |
| V01–V10 | 未执行 | 独立测试记录、真实 PG、发布/回滚演练 |

**最终验收目标：一个平台、多个独立公司、每公司一位主管理员及多员工、统一 AI 服务与成本、独立品牌与钱包、完整业务和数据隔离；复用现有软件，保留历史资产及账务。**
