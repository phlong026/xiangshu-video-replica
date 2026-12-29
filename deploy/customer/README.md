# 客户版唯一默认部署包（CW-032）

本目录是空白环境可重建的客户后端唯一默认交付包：`compose.yaml` +
`bootstrap-base-image.sh` + `healthcheck.py` + 本手册。除本目录与 `deploy/postgres/`、
`deploy/nginx/customer.conf.example`、`deploy/customer.env.example` 之外，
部署不再依赖任何未登记的主机文件（旧 `/opt/video-replica-candidate/compose.yaml`
由 `customer-git-rollout.sh` 的 `CUSTOMER_COMPOSE` 覆盖通道兼容，但不再是必需品）。

正式部署产物排除项（PG-08/PG-09）：internal P0 systemd 单元
（`deploy/systemd/video-replica-api*.service` 等内部单元）与 SQLite backup
timer（`video-replica-backup.*`）不属于本包；历史 operator 工具由 CW-060 的
独立制品交付（`deploy/operator/`），同样不在客户镜像内（构建期实物扫描强制）。

## 0. 前置

- Docker Engine + Compose v2；两份受控配置文件（不入 Git）：
  - `/etc/video-replica/compose.env`：`APP_IMAGE`、`POSTGRES_USER`、`POSTGRES_PASSWORD`、`POSTGRES_DB`
  - `/etc/video-replica/customer.env`：应用配置（模板 `deploy/customer.env.example`；
    `VIDEO_REPLICA_DATABASE_URL` 默认指向本 compose 网络的 `db:5432`）
- nginx 反代（模板 `deploy/nginx/customer.conf.example`）：upstream 即本包 api-1/api-2
  的 `127.0.0.1:8001` / `127.0.0.1:8002`。

## 1. 空白环境重建（API/Worker/Admin）

```bash
# 1) 首个应用镜像（干净基底 + 锁定依赖 + 与 rollout 相同的镜像内检查）
deploy/customer/bootstrap-base-image.sh <git-short-sha>

# 2) 写 /etc/video-replica/compose.env（APP_IMAGE=video-replica-rehearsal-app:<sha> …）
# 3) 先只运行迁移；接着按 §2 provision-empty-customer 导入私有 COS/管理员
docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml run --rm migrate
# 4) 完成 §2 后拉起 API/Worker（生产启动门要求 COS 已配置）
docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml up -d
```

`migrate` 是唯一执行 schema DDL 的角色（一次性容器）；api/worker 通过
`depends_on: service_completed_successfully` 等待其完成后才启动，自身不运行
alembic——多实例不会竞争改 schema。后续发版按 §7 维护窗口执行
`deploy/customer-git-rollout.sh`，迁移期间停掉全部旧 API 和 Worker。

Admin 页面（`client/dist-admin`）由 `customer-git-rollout.sh` 的 SITE 步骤发布到
nginx 的 `/admin/`；空白环境首装时先按手册构建前端制品后再执行该脚本。

## 2. 首次管理员（first admin）

迁移完成后、对空库执行一次性开通（命令与实现一致，重复执行会被
pristine 检查拒绝）：

```bash
docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml run --rm --no-deps \
  --volume /etc/video-replica/cos-bootstrap.json:/etc/video-replica/cos-bootstrap.json:ro api-1 \
  sh -lc 'cd /opt/video-replica/server && python -m app.bootstrap \
  provision-empty-customer --admin-username <ops-admin> \
  --admin-display-name "<显示名>" --cos-config-file /etc/video-replica/cos-bootstrap.json \
  --confirm-empty-database'
```

输出的单次 exchange credential 按运维手册写入 root-only 文件，不进终端回滚历史。

## 3. 连接池预算（全进程）

| 进程 | 数量 | 每进程池上限 |
| --- | --- | --- |
| api-1/api-2 | 2 | `VIDEO_REPLICA_PG_POOL_MAX`，默认 8（硬顶 64，`server/app/db_pg.py`） |
| worker-1..4 | 4 | 同上 |
| worker-viral | 1 | 独立每周关键词采集及云归档，`--viral-collection --idle-seconds 30` |
| worker-publish | 1 | 平台发布投递（协议优先、浏览器兜底）与账号登录态探测，`app.publish_worker --idle-seconds 3`；抖音签名依赖基础镜像内 Node.js |
| migrate | 一次性 | 短连接 |
| 合计 | — | 8×8=64 + 1 + 3（superuser_reserved）= 68 ≤ `max_connections=120`（compose db command） |

上调任一 `VIDEO_REPLICA_PG_POOL_MAX` 前必须复核上式（契约测试：
`server/tests/test_cw032_delivery_package.py`）。

### 3.1 并发度与取小关系

全平台的实际并发由三者取最小，**只调其中一个通常看不到效果**：

```
真实并发 = min( h3_provider_accounts 的 Σconcurrency_limit ,
               worker 实例数 × VIDEO_REPLICA_WORKER_CONCURRENCY ,
               PG 连接余量 ÷ 每个 worker 的连接占用 )
```

- 账号池额度在管理端「视频生成 · 多账号」配置（表 `h3_provider_accounts`）。
- `VIDEO_REPLICA_WORKER_CONCURRENCY` 是**单进程内**并行推进的任务数，默认 1
  （历史串行行为）。4 个 worker 实例 × 并发 4 = 16 路并行。
- 该值**不得超过 `VIDEO_REPLICA_PG_POOL_MAX`**，否则线程在连接池上排队。
  提高并发时请同步上调池上限，并重新复核 §3 的总连接预算。

### 3.2 容器内存上限

两台 API 容器在 compose 里声明 `mem_limit: 2048m` 与同值的 `memswap_limit: 2048m`；
`db` 与各 worker 刻意不设。

- API 进程内会同步跑 ffmpeg（素材兼容件、口播兼容修复、成片归档规范化）。
  设上限后，失控的转码只死在自己的容器内，由 `restart: unless-stopped` 拉起，
  不会再把宿主拖进 OOM、连带同机其他服务（2026-12-18 事故即由此而来）。
- 必须同时设 `memswap_limit`：只设 `mem_limit` 时，Docker 默认还允许容器再用等量的
  swap，超限的转码会先进交换分区抖动而不是被杀——事故宿主正是这样整机卡死的。
  两者相等即对该容器禁用 swap。前提是宿主支持交换限制（`docker info` 的
  `SwapLimit` 为 true；cgroup v2 宿主默认支持），上线前先核对。
- 2048m 的依据：API 常驻 0.4–0.63GB，加一次 2K 成片归档规范化约 709MB（实测），
  再留 HDR 管线的余量。**调低前先复测成片归档的峰值**，否则会误杀正常归档。
- worker 内的口播成片归档仍按原画幅转码，峰值尚未实测；在上限测算完成前不设，
  贸然设限会误杀正常归档。
- `db` 不设上限：它是唯一数据真源，绝不能被 OOM 杀。
- 上限只拦「单个容器失控」，**不保证**多个容器同时冲顶时主机不触发 OOM；真正的
  约束仍是单容器内媒体处理的画幅与并发（兼容件统一收在 1080p 档）。
- 调整上限须同步改契约测试
  `server/tests/test_cw032_delivery_package.py::test_api_services_carry_memory_ceiling_but_data_store_does_not`
  与 `test_api_memory_ceiling_also_caps_swap`，
  改动在下次发布时随 compose 一起生效（`docker compose up -d` 会重建受影响的容器）。

## 4. 备份与恢复（backup 角色）

- 同修订增量发布采用第 7 节的本机逻辑备份。先用同版本 PostgreSQL 隔离还原并核对数据。
  这种备份只覆盖导出快照中的数据库内容，不能抵御整机或磁盘丢失，也不支持任意时间点恢复。
- 需要异地或时间点恢复时另行配置物理备份。宿主机 `deploy/postgres/pitr-backup.sh`（pg_basebackup + WAL，
  `video-replica-pitr-backup.timer`），归档加密/跨区/不可变由
  `VIDEO_REPLICA_PG_PITR_ARCHIVE_HELPER` 平台承担——轮换即平台保留策略，
  本机不删除已发布 base（与实际命令一致）。
- 恢复演练：`deploy/postgres/pitr-restore-drill.sh` + `scripts/pitr_recovery_facts.py`。
- SQLite backup timer 不属于本包（PG-08：正式部署中 SQLite backup=0）。

## 5. 健康检查与发布验证

- 容器级：db `pg_isready`；api `GET /ready`（容器内 `python /opt/video-replica/customer-healthcheck.py`，保留 Host/HTTPS/单客户端转发头）。
- `customer-git-rollout.sh` 在预检阶段暂存客户站和管理站，对照构建产物逐文件
  校验 SHA-256，检查首页及入口 JS。仅公开副本的目录设为 `0755`、普通文件设为
  `0644`。隐藏项、链接或特殊文件会阻止发布。全局 `umask 077` 保持不变。
- 停写前和替换站点前分别复查暂存目录，复制后复查站点目录。VERIFY 逐容器比对镜像 revision 标签，
  检查 `/health?release=<sha>` 和 OpenAPI 路径，并从公开地址读取两站入口和全部静态资源。
  每个响应都须为 HTTP 200 且内容摘要与构建清单一致，返回首页的图标请求也会使验证失败。
- 配置 fail-fast（每项独立、可定位）：缺/错 PG DSN、缺 settings/admin/激活码等
  Fernet/HMAC 根密钥、缺私有 COS、缺 ffmpeg/ffprobe —— 均在启动或就绪检查中
  拒绝启动（可执行验收见 `server/tests/test_cw032_delivery_package.py` 的矩阵，
  其 executable 落点为既有 bootstrap/安全门测试套件）。

## 6. 制品哈希

- 镜像标签：`org.opencontainers.image.revision`（release SHA）、
  `org.opencontainers.image.source-tree`、`video-replica.database-head`。
- 发布备份：`$ROOT/backups/<...>/BACKUP-SHA256SUMS`（站点包 + pg_dump）；
  rollout 从本目录取 compose 后会把 `compose.sha256` 一并写入。
- 锁定依赖：`server/pyproject.toml` + `server/uv.lock`（镜像内 `uv sync --locked`）。

## 7. 部署文件、TLS 与受控升级（上线评审 R02—R06）

所有服务从 `/etc/video-replica/customer.env` 读取环境变量；Compose 插值使用独立的
`/etc/video-replica/compose.env`（chmod 0600，不入 Git）。`env_file` 不会挂载文件：
默认包已将 CA 与 metrics token 以只读文件挂载到应用相同绝对路径，源文件缺失即失败。
COS 导入文件只通过 §2 的一次性 `--volume` 挂载，不留在常驻服务内。
自定义宿主路径可用 `CUSTOMER_ENV_FILE`、`POSTGRES_CA_FILE`、`METRICS_TOKEN_FILE`；
容器目标路径固定，应用配置仍指向 `/etc/video-replica/`。以上变量写入 compose.env。

本包是单宿主拓扑，不能替代生产 PG HA 验收。内置 PG 强制 TLS：

- 管理员配置 `/etc/video-replica/postgres-tls/server.crt` 和 `server.key`，
  证书 SAN 必须含 `DNS:db`；CA 放 `/etc/video-replica/postgresql-ca.pem`。
- `postgres:16-alpine` 使用 postgres UID/GID 70；私钥设 root:70、0640，
  证书 0644，目录 0750、root:70。密钥不入镜像/Git。
- 应用 DSN 使用 `db:5432`、`sslmode=verify-full` 和上述 CA；默认 hba 拒绝非 TLS TCP。
  应用账号按数据库规范使用专用最小权限身份，`POSTGRES_USER` 是数据库引导管理员。
- 默认 bridge 为 `172.30.42.0/24`、gateway `172.30.42.1`；如与宿主冲突，
  在 compose.env 改 `CUSTOMER_NETWORK_SUBNET`/`CUSTOMER_NETWORK_GATEWAY`，同时把
  customer.env 的可信代理改为该 gateway 的精确 `/32`，保留 loopback 供容器探针。
  不信任整个容器子网。Host Nginx 覆盖转发头，API 使用 `--no-proxy-headers`。
  Linux 宿主首次安装必须核验实际原始对端；Docker Desktop 仅作测试，不作为此宿主拓扑。

升级脚本默认从**脚本所在的已安装交付包**读取 compose，与待 clone 的新 SHA 分开；
`CUSTOMER_COMPOSE` 可指定另一个经审核拓扑，`CUSTOMER_COMPOSE_ENV` 可指定配置文件。
先安装/审核本包及其 `../postgres/customer-pg_hba.conf`，再运行升级脚本；源码构建更新
不会隐式更改运行拓扑。拓扑/网段/TLS 变更先在维护窗口按新包完成。

每次升级写 `/opt/video-replica-candidate/app-image.override.json`，覆盖 API、所有已配置
Worker 和 migrate 的镜像，不编辑 compose 原文或密钥文件。升级后人工 Compose 操作必须：

```bash
docker compose --env-file /etc/video-replica/compose.env \
  -f deploy/customer/compose.yaml \
  -f /opt/video-replica-candidate/app-image.override.json ps
```

### 维护窗口与核查

**同一数据库修订的增量发布**使用 `--maintenance --local-backup <基线摘要>`，无需现场人工核账。
数据库修订不同或核查不通过时中止。不要用当次核查输出自动更新基线。

1. 核定实际数据库、应用 DSN、旧镜像、目标提交和拓扑。主机须有 Python 3.11+ 和支持
   `config --format json --no-env-resolution` 的 Compose v2。脚本核对各应用的 env_file、
   数据库地址、配置摘要以及实际数据库名、OID、PG 启动时间和单一修订。维护期间保持
   环境文件和 shell 覆盖稳定，避免输出密钥。用同机 `pg_dump -Fc` 在隔离数据库执行
   `pg_restore --exit-on-error` 并核对版本、索引、钱包、流水、任务和回执，预留回退时间。
2. 在维护前独立核查保留项。用已审核工具包的 SQL 读取指标，以下为默认拓扑示例。
   自定义安装需替换为实际 Compose 文件和配置，后续操作全部沿用同一项目。

   ```bash
   set -eo pipefail
   stack=(docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml)
   override=/opt/video-replica-candidate/app-image.override.json
   if [[ -f "$override" ]]; then stack+=(-f "$override"); fi
   "${stack[@]}" ps --all
   cat deploy/postgres/{admin-billing-preflight,admin-billing-postflight,incremental-billing}.sql |
     "${stack[@]}" exec -T db sh -lc 'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
   ```

   核对无用户计费、历史流水、待核任务及冻结、待核清单和历史来源缺失的已结束记录。
   保存已核查的 `baseline|` 右侧 64 位摘要。来源和改写绑定数量用于观察，不直接判为错误。
   不得仅凭总数一致放行。摘要变化时重新查明差异，禁止清账、补记或改动在途任务来通过检查。
3. 关闭外部入口，保留健康检查和两个站点的白名单。排空普通任务，保留已核查的冻结待核项。
   核清支付、退款和外部请求，记录回执水位，确保回调可持久暂存或幂等重投。暂停其他写入方、
   定时对账、自动拉起任务及直连数据库的监控。检查发布和采集 Worker。窗口内禁止并发发布或重启。
   从已审核工具包根目录运行，独立工具包与生产拓扑的设置见[生产部署手册](../../docs/生产服务器增量部署手册.md)。

   ```bash
   bash deploy/customer-git-rollout.sh --commit "$RELEASE_SHA" --maintenance --local-backup "$BASELINE"
   ```

4. `CHECK_LIVE` 在停写前核查修订和账务。停写后确认应用停止、无其他客户端或预备事务，
   另做本机备份并完整读取归档。自动核账检查钱包、冻结、支付逐单入账、归属、来源、索引及
   保留项摘要。`CHECK_PRE` 与 `CHECK_POST` 比对停写前提下迁移步骤两侧的全部指标和十张表摘要。
   启动前再校验备份 SHA-256。新进程启动即可能写入，`CHECK_VERIFY` 重新核账和比对保留项。
   每轮结果在本次备份目录 `billing-*.txt`。完整读取归档不能替代实际隔离恢复演练。
5. 核对所有已配置服务的镜像、版本、探活、站点资产和回执。收到 `SUCCESS` 并通过业务检查
   后逐步恢复对账、回执消费和流量。遇到异常或失联按下节处置。

**改变数据库修订的升级**需另行评估迁移和恢复方案，按实际起点演练。保留交互兼容入口
`--maintenance`，无终端时使用 `--maintenance --confirm-files`。在 `WAIT_PRE` 核对停写、
旧修订、备份、前检 SQL 和账务后提交 `PRE <完整 SHA>`。在 `WAIT_POST` 复核后检 SQL、修订、
索引、原有账务和外部回执后提交 `POST <完整 SHA>`。每阶段限 30 分钟，文件模式仅写入当次日志
指定的对应路径。两种模式互斥，不得为绕过自动核账失败改用兼容入口。

### 失败处置与限定回退

停写后失败时，脚本尝试停止应用，保留现场和备份，不自动恢复旧镜像、站点或数据库。
`FAILED_MAINTENANCE` 表示已核验应用停止。`FAILED_STOP_UNCONFIRMED`、进程被杀、
主机故障或日志中断均须按停止状态未知处理。保持外部隔离，检查全部容器、残留迁移、
PG 事务、所有修订、索引和外部回执，禁止直接重跑发布或执行 `compose up`。

**同修订回退不执行数据库降级。** 核对本次备份校验和、原修订和索引、停写快照、队列与外部
回执。仅在无未对齐写入、旧版兼容且获准回退时，按 `running-images-before.json` 和原覆盖
文件恢复原先运行的服务，同时恢复客户站和管理站，再验镜像、资产、账务及领取功能。
出现新版原片交付、同一改写任务多轮冻结或未知回执时不得直接拉起旧版，优先验证兼容修复。

仅限经演练且另行批准的 #247 起点 `20261227T1200_admin_read` 已升级至单头
`20261227T1300_merge_admin_billing`，确认持续停写、无新业务或外部副作用、
无新增来源、绑定或旧键冲突，才可用新版本的迁移代码执行一次分支降级。
确认 `source_kind_present`、`rewrite_binding_present`、`active_old_key_collision_groups`
均为 0，另行核实所有业务写入和外部副作用。先核实当前覆盖文件指向此次已验证的新镜像。
默认拓扑下在新候选版本的
`server` 目录执行下列命令，使用该版本的虚拟环境和已核验的生产连接配置。

```bash
PGOPTIONS='-c lock_timeout=5s' .venv/bin/alembic downgrade 20261226T1000_billing_task_facts@20261224T1000_replica_pipeline_diagnostic_refs
```

若使用默认交付镜像，以上命令等价于在同一已核验的 Compose 项目内执行以下一次性任务。
二者只选一个。

```bash
stack=(docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml)
stack+=(-f /opt/video-replica-candidate/app-image.override.json)
"${stack[@]}" run --rm --no-deps --pull never -T migrate sh -lc \
  'cd /opt/video-replica/server && PGOPTIONS="-c lock_timeout=5s" alembic downgrade 20261226T1000_billing_task_facts@20261224T1000_replica_pipeline_diagnostic_refs'
```

仅当确认迁移未提交或已完整回退，且 `SELECT version_num FROM alembic_version`
仅有原修订一行，原索引（含 `billing_reconciliation_active_key` 和
`billing_reconciliation_open_key`）、账务摘要、队列和回执水位均一致，旧版对账在副本验证通过，
才可另行批准按备份恢复旧版成套制品。核对 `running-images-before.json` 的逐服务
镜像 ID 和原启用清单，不启动原本未运行的可选 Worker。若有新写入、未知状态、
索引冲突或回退失败，保持停写，保留新事实并优先验证兼容现有数据库的修复版。
实际覆盖生产库前须先在隔离环境对齐新增事实并另行取得明确授权。

探针脚本来自已安装交付包，以只读 bind 挂载到镜像外固定路径；回滚到没有新探针模块的旧应用镜像时也能执行，无需为探针预先升级应用。

构建基底依次取非空环境变量 `VIDEO_REPLICA_BUILD_BASE_IMAGE`、主机普通文件
`/opt/video-replica-candidate/build-base-image.id`、当前应用镜像。文件限 root 写入，不可使用
符号链接，仅放一行完整镜像 ID（`sha256:` 和 64 位小写十六进制）。镜像缺失、ID 不符或
依赖不匹配均中止。需要新基底时按本包 bootstrap 构建，保留旧运行镜像供回退。

PITR 的物理复制连接有独立 TLS-only HBA 规则，备份账号仍须按数据库规范授予 REPLICATION 权限；`all` 数据库规则不能替代 replication 条目。

## 8. 日志轮转与留存

应用日志只写 stderr（`server/app/logging_setup.py` 不装文件 handler），容器内由
docker json-file 驱动收集——它是唯一落盘路径。本包在 `compose.yaml` 顶部以
`x-logging: &default-logging` 锚点为**全部 10 个服务**（db/migrate/api/worker 全量）
统一约束轮转：

- `max-size: "10m"`、`max-file: "5"`：每容器最多 5 份 × 10 MB（约 50 MB），
  超限滚动丢弃最旧一份；全栈上限约 500 MB。
- 当前与轮转文件位于宿主 `/var/lib/docker/containers/<id>/<id>-json.log*`。
- 参数是契约：调整后 `server/tests/test_cw032_delivery_package.py` 的轮转断言会失败，
  必须同步本节与测试。

查看与排障（`--env-file` 同 §1）：

```bash
# 最近 30 分钟的 API 日志（服务名任选 api-1/api-2/worker-*/db）
docker compose --env-file /etc/video-replica/compose.env \
  -f deploy/customer/compose.yaml logs --since 30m api-1

# 持续跟踪发布 worker
docker compose --env-file /etc/video-replica/compose.env \
  -f deploy/customer/compose.yaml logs -f worker-publish
```

应用日志行格式 `%(asctime)s %(levelname)s %(name)s %(message)s`；请求与任务日志带
`request_id`/任务编号，可直接 `grep` 过滤。管理端「生成记录 → 任务诊断」按任务编号/
问题编号查重试历史与上游诊断（P1-8），是不依赖日志文件的直接入口。

留存边界：json-file 轮转只保留最近约 50 MB/容器，**不承担长期审计留存**；需要长期
留存或集中检索时由宿主侧采集承担（journald 转发、对象存储归档或外部日志平台），本包不内置。
