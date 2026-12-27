# 管理后台性能基准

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
