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

- 物理备份：宿主机 `deploy/postgres/pitr-backup.sh`（pg_basebackup + WAL，
  `video-replica-pitr-backup.timer`），归档加密/跨区/不可变由
  `VIDEO_REPLICA_PG_PITR_ARCHIVE_HELPER` 平台承担——轮换即平台保留策略，
  本机不删除已发布 base（与实际命令一致）。
- 恢复演练：`deploy/postgres/pitr-restore-drill.sh` + `scripts/pitr_recovery_facts.py`。
- SQLite backup timer 不属于本包（PG-08：正式部署中 SQLite backup=0）。

## 5. 健康检查与发布验证

- 容器级：db `pg_isready`；api `GET /ready`（容器内 `python /opt/video-replica/customer-healthcheck.py`，保留 Host/HTTPS/单客户端转发头）。
- 发布级：`customer-git-rollout.sh` VERIFY——镜像 revision 标签逐容器比对、
  前端/admin 资产指纹、`/health?release=<sha>`、OpenAPI 路径存在性。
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

发布前由 DBA 核定实际数据库、应用 DSN、旧镜像标签、单一修订、目标提交和拓扑。
用实际起点在隔离副本演练升级、故障和恢复，核实物理备份、异地 WAL、PITR 及恢复时长。
按业务批准的恢复目标确定最迟中止时间。发布脚本的 pg_dump 只供留证。
主机须有 Python 3.11+ 和支持 `config --format json --no-env-resolution` 的 Compose v2。
脚本核验所有应用服务使用同一绝对路径的 env_file 和同一数据库地址。两次确认后复核
环境文件路径、两份源文件及 Compose 生效环境的摘要。维护期间保持配置和 shell 覆盖
稳定，避免输出已解析的密钥。迁移容器通过实际 DSN 比对备份库的数据库名、库 OID、
PG 启动时间和唯一旧修订，全部相符后才执行升级。

1. 关闭外部业务入口，保留发布机访问健康检查、客户与管理页面的白名单。排空在途任务，
   核清支付、退款和外部请求，记录回执水位，确保回调可持久暂存或幂等重投。暂停人工及
   定时对账、旧版工具、额外实例、自动拉起任务和直连数据库的监控。维护期间禁止其他
   部署或重启宿主。核对 Compose 项目及全部写入方，包含可选的采集、发布 Worker。
2. 在已审核的交付包根目录，通过 `ssh -t` 登录唯一发布主机后执行下列命令。
   将 `RELEASE_SHA` 设置为审核通过的完整提交。无终端时按[生产部署手册](../../docs/生产服务器增量部署手册.md)
   使用 `--confirm-files`，逐次人工提交当次确认文件。
   脚本验证旧镜像与数据库修订相符，构建新镜像并记录旧镜像 ID、站点和配置。
   停止各服务后核验容器状态、数据库其他客户端连接和预备事务，再备份数据库。

   ```bash
   bash deploy/customer-git-rollout.sh --commit "$RELEASE_SHA" --maintenance
   ```

3. 在 `WAIT_PRE` 时从第二个操作会话复核停写、物理恢复点、旧修订、索引、备份校验和、
   任务队列及账务基线。下列命令适用于默认拓扑，`RELEASE_SHA` 为核准的完整 40 位提交。
   使用自定义拓扑或配置时须与发布脚本一致。保存核查结果并退出所有数据库会话。

   ```bash
   stack=(docker compose --env-file /etc/video-replica/compose.env -f deploy/customer/compose.yaml)
   override=/opt/video-replica-candidate/app-image.override.json
   if [[ -f "$override" ]]; then stack+=(-f "$override"); fi
   sql=/opt/video-replica-candidate/releases/$RELEASE_SHA/deploy/postgres
   "${stack[@]}" ps --all
   "${stack[@]}" exec -T db sh -lc 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' \
     < "$sql/admin-billing-preflight.sql"
   ```

   确认冲减凭证、钱包余额、冻结、流水、待结算和回执记录，解释所有异常后，在发布
   终端输入 `PRE <完整 SHA>`。脚本再次检查停写和旧修订，固定新镜像 ID，执行一次
   迁移。默认锁等待上限为 5 秒。超时或断线后先核实事务状态。
4. 在 `WAIT_POST` 时保持停写，重复上面的核查，并补做下列检查。

   ```bash
   "${stack[@]}" exec -T db sh -lc 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' \
     < "$sql/admin-billing-postflight.sql"
   ```

   核对目标单头、新索引、归属和绑定，比较原列摘要、钱包、队列及回执水位。SQL
   退出码只表示执行结果。由 DBA 与财务共同核准核查内容后输入 `POST <完整 SHA>`。
   两次确认分别限时 30 分钟。输入错误、超时或发现差异时中止并维持维护状态。
5. 脚本复核停写、修订和覆盖文件后重建 API 和 Worker，再更新两套站点并检查各容器
   镜像 ID、版本、探活及资产。新进程启动即可能写入。收到 `SUCCESS` 后由负责人核验
   内部白名单，逐步恢复对账、回执消费和外部流量。真实 HA、COS、反代和故障恢复
   仍须在 staging 验收。

### 失败处置与限定回退

停写后失败时，脚本尝试停止应用，保留现场和备份，不自动恢复旧镜像、站点或数据库。
`FAILED_MAINTENANCE` 表示已核验应用停止。`FAILED_STOP_UNCONFIRMED`、进程被杀、
主机故障或日志中断均须按停止状态未知处理。保持外部隔离，检查全部容器、残留迁移、
PG 事务、所有修订、索引和外部回执，禁止直接重跑发布或执行 `compose up`。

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
"${stack[@]}" run --rm --no-deps --pull never -T migrate sh -lc \
  'cd /opt/video-replica/server && PGOPTIONS="-c lock_timeout=5s" alembic downgrade 20261226T1000_billing_task_facts@20261224T1000_replica_pipeline_diagnostic_refs'
```

仅当确认迁移未提交或已完整回退，且 `SELECT version_num FROM alembic_version`
仅有原修订一行，原索引（含 `billing_reconciliation_active_key` 和
`billing_reconciliation_open_key`）、账务摘要、队列和回执水位均一致，旧版对账在副本验证通过，
才可另行批准按备份恢复旧版成套制品。核对 `running-images-before.json` 的逐服务
镜像 ID 和原启用清单，不启动原本未运行的可选 Worker。若有新写入、未知状态、
索引冲突或回退失败，保持停写，保留新事实并优先验证兼容现有数据库的修复版。
灾备恢复须先在隔离环境对齐新增事实并由业务与 DBA 核准。

探针脚本来自已安装交付包，以只读 bind 挂载到镜像外固定路径；回滚到没有新探针模块的旧应用镜像时也能执行，无需为探针预先升级应用。

旧镜像若没有 Node，升级镜像构建会明确失败：先用本包 bootstrap 构建含 Node 的新基底，再通过 `VIDEO_REPLICA_BUILD_BASE_IMAGE` 指定它；不在运行容器里临时安装依赖。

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
