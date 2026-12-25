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
脚本每次重建本机 `perf_bench_test`，先用一次性管理员密码登录，再通过 FastAPI
TestClient 串行测量 12 个场景。用同一份脚本和参数分别运行两个版本，输出文件分开保存。

```bash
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
此处耗时包含应用处理和数据库往返，不涵盖公网、浏览器绘制或并发吞吐。
