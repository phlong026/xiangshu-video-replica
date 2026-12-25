# 性能基准与代码量基线（PERF-BASELINE-20261225）

这里回答三个可以用数字回答的问题，并且每次改动后都能按同一口径重跑：

1. **核心功能的时间花在哪**——一键复刻从受理到交付，每个阶段多久、多少是等供应商、
   多少是系统自己在空等（`bench_pipeline.py`）；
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

一键复刻基准默认用零延迟替身，量到的是**纯内部开销**；加上
`--provider-delay analysis=90 --provider-delay image=60 --provider-delay video=300 --provider-delay qc=47`
可以按生产量级给替身加延迟，看内部开销在真实端到端时间里占多少。

每次运行都会重建 `perf_bench_test` 并迁移到 head，所以几个基准**不要同时跑**；
每个基准各自带 `--out`，结果 JSON 里有提交号和环境信息，前后两份一比即可。

## 回归测试

`server/tests/test_perf_budgets_pg.py` 走普通 pytest，和其它 PG 用例一样用测试夹具。
预算只能随优化下调；要上调，请在评审里说明多出来的每一条查询为什么必要。

## 口径说明

- 语句数在 psycopg 游标处计数（`bench_kit.counting_execute`），不含 `BEGIN`/`COMMIT`；
  事务数以每个事务开头固定的 `set_config('app.request_id', …)` 计。这样 CI 的 PG
  夹具不必预加载 `pg_stat_statements` 也成立；装了该扩展时额外给出逐条语句的
  PG 执行耗时。
- 子任务表的时间戳只有秒级精度，阶段边界一律取 Worker 驱动时刻。
- 一键复刻基准的四个 Worker 是同一进程里的四个线程，共用一个连接池；生产是四个
  单线程进程。领取只依赖数据库行锁，两者等价，差别只在按进程节流的维护扫描次数。
