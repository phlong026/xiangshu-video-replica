#!/bin/bash
# 基准专用的私有 PostgreSQL 16 集群（PERF-BASELINE-20261225）。
#
# 为什么单独起一个：共享测试夹具（scripts/pg-fixture.sh，5433）会被并发的测试
# 和别的会话搅动，毫秒级耗时和语句计数都会串进别人的流量。基准集群端口、
# 数据目录、关键参数全部写死，任何机器上按同一份配置跑，结果才可比。
#
# 用法：bench_pg.sh {init|start|stop|restart|status|reset}
#   init    初始化数据目录并写入固定配置（已存在则跳过）
#   start   后台启动并等待可连接（Windows 下必须脱离当前 shell 的 stdio，
#           否则 pg_ctl 的子进程会占住管道让调用方一直等）
#   reset   drop 并重建基准库 perf_bench_test（迁移由基准脚本自己跑）
#
# 二进制目录：优先 $PGBIN，其次 PATH 上的 initdb，最后 Windows 默认安装位置。
set -euo pipefail

PORT="${BENCH_PG_PORT:-55433}"
ROOT="${BENCH_PG_ROOT:-/c/pgperf}"
DATA="$ROOT/data"
LOG="$ROOT/server.log"
ADMIN_DSN="postgresql://testuser:testpass@localhost:$PORT/postgres"
BENCH_DB="perf_bench_test"

if [ -n "${PGBIN:-}" ]; then
  :
elif command -v initdb >/dev/null 2>&1; then
  PGBIN="$(dirname "$(command -v initdb)")"
elif [ -d "/c/Program Files/PostgreSQL/16/bin" ]; then
  PGBIN="/c/Program Files/PostgreSQL/16/bin"
else
  echo "找不到 PostgreSQL 16 的 bin 目录，请设置 PGBIN" >&2
  exit 2
fi

to_native() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else readlink -f -- "$1"; fi
}

wait_ready() {
  for _ in $(seq 1 30); do
    if PGPASSWORD=testpass PGCONNECT_TIMEOUT=3 "$PGBIN/psql" -w -h localhost -p "$PORT" \
      -U testuser -d postgres -tAc "select 1" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "集群 $PORT 在 30 秒内没有就绪，见 $LOG" >&2
  return 1
}

running() {
  "$PGBIN/pg_ctl" -D "$(to_native "$DATA")" status >/dev/null 2>&1
}

case "${1:-status}" in
  init)
    if [ -f "$DATA/PG_VERSION" ]; then
      echo "数据目录已存在：$DATA"
    else
      mkdir -p "$ROOT"
      printf 'testpass' > "$ROOT/pwfile"
      # UTF8 + C 排序规则：排序行为与机器区域设置无关。
      "$PGBIN/initdb" -D "$(to_native "$DATA")" -U testuser -A md5 \
        --pwfile="$(to_native "$ROOT/pwfile")" -E UTF8 --locale=C
      rm -f "$ROOT/pwfile"
      cat > "$ROOT/bench.conf" <<EOF
# 基准集群固定配置：不依赖机器默认值，保证前后对比口径一致。
listen_addresses = 'localhost'
port = $PORT
max_connections = 300
shared_buffers = 512MB
effective_cache_size = 2GB
work_mem = 16MB
maintenance_work_mem = 128MB
# 保持默认的持久化语义（fsync / synchronous_commit 开），不靠关日志放大写性能。
fsync = on
synchronous_commit = on
full_page_writes = on
checkpoint_timeout = 10min
# 逐条语句耗时明细来自 pg_stat_statements（必须在所有后端预加载才看得到应用连接）。
shared_preload_libraries = 'pg_stat_statements'
pg_stat_statements.max = 10000
pg_stat_statements.track = all
track_io_timing = on
logging_collector = on
log_directory = 'log'
log_min_duration_statement = -1
log_timezone = 'UTC'
EOF
      printf "\ninclude = '%s'\n" "$(to_native "$ROOT/bench.conf" | tr '\\' '/')" >> "$DATA/postgresql.conf"
      echo "已初始化 $DATA（端口 $PORT）"
    fi
    ;;
  start)
    if running; then
      echo "集群已在运行（端口 $PORT）"
    else
      mkdir -p "$ROOT"
      nohup "$PGBIN/pg_ctl" -D "$(to_native "$DATA")" -l "$(to_native "$LOG")" start \
        </dev/null >/dev/null 2>&1 &
      wait_ready
      echo "集群已启动（端口 $PORT）"
    fi
    PGPASSWORD=testpass "$PGBIN/psql" -w -h localhost -p "$PORT" -U testuser -d postgres \
      -tAc "SELECT 1 FROM pg_database WHERE datname = '$BENCH_DB'" | grep -q 1 || \
      PGPASSWORD=testpass "$PGBIN/psql" -w -h localhost -p "$PORT" -U testuser -d postgres \
        -c "CREATE DATABASE $BENCH_DB"
    ;;
  stop)
    if running; then
      "$PGBIN/pg_ctl" -D "$(to_native "$DATA")" stop -m fast -w -t 30
    else
      echo "集群未在运行"
    fi
    ;;
  restart)
    "$0" stop
    "$0" start
    ;;
  reset)
    PGPASSWORD=testpass "$PGBIN/psql" -w -h localhost -p "$PORT" -U testuser -d postgres \
      -c "DROP DATABASE IF EXISTS $BENCH_DB WITH (FORCE)" \
      -c "CREATE DATABASE $BENCH_DB"
    echo "已重建 $BENCH_DB（$ADMIN_DSN）"
    ;;
  status)
    if running; then
      echo "运行中（端口 $PORT）；基准库 DSN：${ADMIN_DSN%/postgres}/$BENCH_DB"
    else
      echo "未运行"
      exit 1
    fi
    ;;
  *)
    echo "用法：$0 {init|start|stop|restart|status|reset}" >&2
    exit 2
    ;;
esac
