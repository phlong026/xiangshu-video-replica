# 性能基准与代码量基线（PERF-BASELINE-20261225）

这里回答三个可以用数字回答的问题，并且每次改动后都能按同一口径重跑：

1. **核心功能的时间花在哪**——一键复刻从受理到观测到交付的时间、各阶段驱动记录、
   供应商替身与 FFmpeg 耗时（`bench_pipeline.py`）；
2. **一个请求、一轮 Worker 空转要发多少 SQL**——与机器快慢无关的硬指标
   （`bench_api.py`、`bench_worker_idle.py`）；
3. **代码有多少、在哪、多少可能是死的**（`code_metrics.py`）。

毫秒级耗时会随机器变化，只用于同一台机器上的前后对比；语句数、事务数、轮询
退避秒数是确定的，由 `tests/test_perf_budgets_pg.py` 钉成预算进 CI，回退即失败。

## 起一个私有集群

不要用共享测试夹具（`scripts/pg-fixture.sh`，5433）跑基准：并发测试和别的会话的
流量会混进来。`bench_pg.sh` 起一个端口 55433、配置写死的独立集群：

```bash
bash server/benchmarks/bench_pg.sh init      # 第一次
bash server/benchmarks/bench_pg.sh start
# PostgreSQL 不在 PATH 上时：PGBIN="/path/to/postgres/bin" bash ...
```

需要本机有 PostgreSQL 16 的二进制（Windows 默认取 `C:\Program Files\PostgreSQL\16\bin`）。
跑完 `bash server/benchmarks/bench_pg.sh stop`。

## 复测管理后台

按上文启动独立 PostgreSQL，在 `server/` 下显式设置 `VIDEO_REPLICA_BENCH_PG_ADMIN_URL`。
脚本每次重建本机 `perf_bench_test`，用一次性管理员密码登录，再通过 FastAPI
TestClient 测量 12 个场景。用同一份脚本和参数分别运行两个版本，输出文件分开保存。

```bash
python benchmarks/bench_admin.py --size 10000 --settled --warmup 1 --iterations 5 --concurrency 4 --out benchmarks/results/admin-10000-c4.json
python benchmarks/bench_admin.py --size 1000 --settled --warmup 1 --iterations 6 --out benchmarks/results/admin-1000.json
python benchmarks/bench_admin.py --size 400 --settled --warmup 2 --iterations 12 --out benchmarks/results/admin-400.json
python benchmarks/bench_admin.py --size 400 --warmup 2 --iterations 10 --out benchmarks/results/admin-history.json
python benchmarks/bench_admin.py --size 50 --settled --warmup 2 --iterations 10 --out benchmarks/results/admin-50.json
```

`--size N` 生成各 N 个客户、设备和视频，5N 个任务、10N 条心跳、N 笔详情授权和
⌊N/2⌋ 笔文案授权。加 `--settled` 时每笔授权附结算流水，省略时测试历史钱包回退。
用 `--cases usage used` 可单测使用量排序和已使用筛选。每轮校验状态、业务断言和完整响应摘要。
夹具按数据库当天构造，跨版本应在同一天核对各场景的 `response_sha256`，再比较中位数、
P95、SQL 次数和数据库执行时间。多轮对比合并 `samples` 后计算分位数，保留各轮原始数据。
默认 `--concurrency 1` 串行采集 SQL。并发时每个客户端用同一管理员账号独立登录，
各自持有会话和 CSRF 令牌。每个场景先等所有客户端完成各自的预热，再并发采样。
例如上面的万级命令每个场景预热 4 次，正式采样 20 次。单次 `wall_ms` 包含应用处理和
数据库往返，到收到响应为止。并发模式的 SQL 计数窗口无法区分请求，故省略 SQL 指标。

并发 `rps` 用正式请求总数除以整批墙钟秒数（`batch_wall_ms` 除以 1000），含线程调度、
响应解析、业务校验和摘要计算，排除登录和预热。多轮合并时用总请求数除以总批次秒数。
`samples` 按客户端编号保存每次正式请求的耗时、状态、响应摘要和异常类型。
`errors` 计入预热和正式请求的失败次数，摘要不一致另计一次。出现错误时保存当前场景后
退出，只比较错误为零且摘要一致的结果。所有耗时均来自进程内测试，排除公网和浏览器绘制。

## 跑基准

都在 `server/` 目录下执行，用项目的虚拟环境；一键复刻基准还需要 PATH 上有
**真实的** ffmpeg（不是启动器垫片）：

```bash
python benchmarks/bench_api.py --iterations 200 --out benchmarks/results/api-<标签>.json
python benchmarks/bench_worker_idle.py --rounds 200 --out benchmarks/results/worker-idle-<标签>.json
python benchmarks/bench_pipeline.py --runs 3 --out benchmarks/results/pipeline-<标签>.json
python benchmarks/code_metrics.py --out benchmarks/results/code-metrics.json
```

结果 JSON 落在 `benchmarks/results/`，该目录在 `.gitignore` 里——本仓库公开发布，
验收证据不入库；要留存对比数据请另存（提交信息里只写结论数字）。

一键复刻使用固定的 15 秒视频、内存存储、模拟用户和模型替身。默认不加延迟。可用
`--provider-delay analysis=1 --provider-delay image=1 --provider-delay video=1 --provider-delay qc=0.5`
重复测试加入外部延迟后的耗时。每次质检分别计时，合计以实际调用次数为准。

每次运行都会删除并重建本机 `perf_bench_test` 并迁移到 head，几个基准**不要同时跑**。
自定义端口时，启动脚本的 `BENCH_PG_PORT`、`BENCH_PG_ROOT` 与运行基准时的
`VIDEO_REPLICA_BENCH_PG_ADMIN_URL` 须指向同一个私有实例。前后两次应使用同一脚本、
同一份媒体夹具和相同参数。只在全部轮次均交付时比较中位数。

## 分阶段复测工作台和服务端

工作台基准在 `client/` 下用 PowerShell 执行。每轮使用新目录，保留每个场景的 60 个计时样本和计数，另有 10 次预热。未设置环境变量时只跑一次行为断言。

```powershell
$env:STUDIO_BENCH_DIR = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))).FullName
try {
  Write-Output $env:STUDIO_BENCH_DIR
  node ../node_modules/vitest/vitest.mjs run src/studio/StudioWorkspace.test.tsx src/studio/live.test.ts -t '工作台基准' --no-file-parallelism
} finally { Remove-Item Env:STUDIO_BENCH_DIR }
```

保持测试文件和依赖版本一致，只切换参与比较的生产文件。交替先后顺序，各跑四轮，合并样本比较中位数和 P95。编辑按一次草稿更新计，报价按一次打开到取消计，轮询按 50 次合并计。计数除以样本数后再比较。前端使用 jsdom 和接口替身，不能代表浏览器绘制或网络耗时。

服务端在 `server/` 下执行。先按上文启动专用本机 PostgreSQL，显式设置 `VIDEO_REPLICA_BENCH_PG_ADMIN_URL` 指向该实例的 `postgres` 库，预先建好输出目录。每个命令都会重建 `perf_bench_test`，必须串行执行并为不同版本保留独立输出。

```bash
python benchmarks/bench_generation_records.py --size 500 --warmup 3 --iterations 15 --out benchmarks/results/records.json
python benchmarks/bench_regeneration.py --warmup 5 --iterations 30 --out benchmarks/results/regen.json
python -m benchmarks.bench_analysis_lifecycle --samples 60 --output benchmarks/results/lifecycle.json
```

生成记录先核对各场景的响应摘要和 SQL 数。重生成核对预扣和任务替换关系，重放结果由回归测试检查。拆解及长提示词各预热 2 次，检查任务终态、钱包和账本。模型和存储使用本地替身。造数、建库和结果断言均不计入业务耗时。

## 回归测试

`server/tests/test_perf_budgets_pg.py` 走普通 pytest，和其它 PG 用例一样用测试夹具。
预算只能随优化下调；要上调，请在评审里说明多出来的每一条查询为什么必要。

## 口径说明

- 语句数在 psycopg 游标处计数（`bench_kit.counting_execute`），不含 `BEGIN`/`COMMIT`；
  事务数以每个事务开头固定的 `set_config('app.request_id', …)` 计。这样 CI 的 PG
  夹具不必预加载 `pg_stat_statements` 也成立；装了该扩展时额外给出逐条语句的
  PG 执行耗时。
- 从受理返回开始计时，每 250 毫秒新建连接检测一次终态，墙钟时间包含观测延迟。
  部分子任务时间戳只有秒级精度，亚秒级耗时请看 `drives`。相邻驱动间隔
  `waiting_drive_intervals_s` 包含子任务执行时间，不能全部算作空等。
- 四个 Worker 线程共享进程和连接池。结果只适用于当前机器和负载，未测生产多进程吞吐。
