#!/usr/bin/env bash
# Deploy one audited Git commit to the existing customer stack.
set -Eeuo pipefail

usage() {
  echo "usage: $0 --commit <40-character-git-sha> --maintenance [--local-backup <baseline-sha256> | --confirm-files]" >&2
  exit 2
}

RELEASE_SHA=""
MAINTENANCE=0
CONFIRM_FILES=0
LOCAL_BASELINE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --commit)
      RELEASE_SHA="${2:-}"
      shift 2
      ;;
    --maintenance) MAINTENANCE=1; shift ;;
    --local-backup)
      [[ -z "$LOCAL_BASELINE" && "${2:-}" =~ ^[0-9a-f]{64}$ ]] || usage
      LOCAL_BASELINE="$2"
      shift 2
      ;;
    --confirm-files) CONFIRM_FILES=1; shift ;;
    *) usage ;;
  esac
done
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]] || usage
[[ "$MAINTENANCE" == 1 ]] || usage
if [[ -n "$LOCAL_BASELINE" ]]; then
  [[ "$CONFIRM_FILES" == 0 ]] || usage
else
  [[ -t 0 || "$CONFIRM_FILES" == 1 ]] || usage
fi

ROOT="/opt/video-replica-candidate"
REPO_URL="${VIDEO_REPLICA_GIT_REPO_URL:-https://github.com/z7hh2s48ct-cmyk/xiangshu-video-replica}"
SOURCE="$ROOT/releases/$RELEASE_SHA"
SITE="/www/wwwroot/video.zszhj.cn"
# CW-019: the admin console is an independent build artifact (client/dist-admin,
# base /admin/). It is deployed beside the customer web root and must be replaced
# in the same run as $SITE, so the two artifacts never serve bytes from different
# release SHAs. Nginx serves it with
#   location ^~ /admin/ { alias <ADMIN_SITE>/; try_files $uri $uri/ /admin/index.html; }
# (deploy/nginx/customer.conf.example). That location block must already be in
# place before the first release built by this script is rolled out, otherwise
# the VERIFY step below fails and the script attempts to stop the application.
ADMIN_SITE="${SITE}-admin"
# CW-032: the compose topology is a registered in-repo artifact
# (deploy/customer/compose.yaml — the single default delivery package), not an
# unregistered /opt/video-replica-candidate host file. Legacy hosts may still
# redirect via CUSTOMER_COMPOSE=, but no longer need to.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Installed, reviewed topology is independent of the not-yet-fetched release.
COMPOSE="${CUSTOMER_COMPOSE:-$SCRIPT_DIR/customer/compose.yaml}"
COMPOSE_ENV="${CUSTOMER_COMPOSE_ENV:-/etc/video-replica/compose.env}"
IMAGE_OVERRIDE="$ROOT/app-image.override.json"
SERVICE_USER="video-replica"
PUBLIC_ORIGIN="https://video.zszhj.cn"
NODE_BUILD_IMAGE="node:24-bookworm-slim"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
SHORT_SHA="${RELEASE_SHA:0:7}"
BACKUP="$ROOT/backups/git-$SHORT_SHA-$STAMP"
BUILD_CTX="$ROOT/build-git-$SHORT_SHA-$STAMP"
STAGE_SITE="$ROOT/site-git-$SHORT_SHA-$STAMP"
STAGE_ADMIN_SITE="$ROOT/admin-site-git-$SHORT_SHA-$STAMP"
LOG="$ROOT/deploy-git-$SHORT_SHA-$STAMP.log"
STATUS="$ROOT/deploy-git-$SHORT_SHA-$STAMP.status"
NEW_IMAGE="video-replica-rehearsal-app:$RELEASE_SHA-git"
REQUIRED_SERVICES=(api-1 api-2 worker-1 worker-2 worker-3 worker-4)
OPTIONAL_SERVICES=(worker-viral worker-publish)
WORKER_SERVICES=(worker-1 worker-2 worker-3 worker-4)
SERVICES=("${REQUIRED_SERVICES[@]}")
ROLLBACK_SERVICES=()
declare -A ROLLBACK_IMAGE_IDS=()
ROLLBACK_IMAGE_ROWS=""
CUTOVER_STARTED=0
umask 077

compose() {
  local files=(-f "$COMPOSE")
  if [[ -f "$IMAGE_OVERRIDE" ]]; then
    files+=(-f "$IMAGE_OVERRIDE")
  fi
  timeout -k 10s 360s docker compose --env-file "$COMPOSE_ENV" "${files[@]}" "$@"
}

write_image_override() {
  python3 - "$@" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
image = sys.argv[2]
services = sys.argv[3:]
if not services or any(not re.fullmatch(r"[a-z0-9-]+", s) for s in services):
    raise SystemExit("invalid application service inventory")
temporary = path.with_suffix(".tmp")
with temporary.open("w", encoding="utf-8") as stream:
    os.chmod(temporary, 0o600)
    json.dump({"services": {s: {"image": image} for s in services}}, stream)
    stream.write("\n")
temporary.replace(path)
PY
}

snapshot_running_images() {
  local service cid image reference head running
  ROLLBACK_SERVICES=()
  ROLLBACK_IMAGE_IDS=()
  ROLLBACK_IMAGE_ROWS=""
  OLD_IMAGE=""
  OLD_IMAGE_DB_HEAD=""
  for service in "${SERVICES[@]}"; do
    cid=$(compose ps -q "$service") || return 1
    if [[ -z "$cid" ]]; then
      if printf '%s\n' "${REQUIRED_SERVICES[@]}" | grep -Fxq "$service"; then
        echo "PRECHECK_FAILED: required service is not running: $service" >&2
        return 1
      fi
      continue
    fi
    running=$(docker inspect -f '{{.State.Running}}' "$cid") || return 1
    [[ "$running" == "true" ]] || return 1
    image=$(docker inspect -f '{{.Image}}' "$cid") || return 1
    [[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    reference=$(docker inspect -f '{{.Config.Image}}' "$cid") || return 1
    head=$(docker image inspect -f '{{index .Config.Labels "video-replica.database-head"}}' "$image") || return 1
    if [[ -z "$OLD_IMAGE" ]]; then
      OLD_IMAGE="$image"
      OLD_IMAGE_DB_HEAD="$head"
    fi
    # 热修可能只发布 API；允许镜像不同，但必须共享同一 schema 契约。
    if [[ -z "$head" || "$head" == "<no value>" || "$head" != "$OLD_IMAGE_DB_HEAD" ]]; then
      echo "PRECHECK_FAILED: incompatible running image database head: $service" >&2
      return 1
    fi
    ROLLBACK_SERVICES+=("$service")
    ROLLBACK_IMAGE_IDS["$service"]="$image"
    ROLLBACK_IMAGE_ROWS+=$(printf '%s\t%s\t%s\t%s' "$service" "$image" "$reference" "$head")$'\n'
  done
}

verify_running_image_snapshot() {
  local service cid image expected
  for service in "${SERVICES[@]}"; do
    cid=$(compose ps -q "$service") || return 1
    expected="${ROLLBACK_IMAGE_IDS[$service]:-}"
    if [[ -z "$expected" && -z "$cid" ]]; then
      continue
    fi
    if [[ -z "$expected" || -z "$cid" ]]; then
      echo "PRECHECK_FAILED: running service changed after snapshot: $service" >&2
      return 1
    fi
    image=$(docker inspect -f '{{.Image}}' "$cid") || return 1
    if [[ "$image" != "$expected" ]]; then
      echo "PRECHECK_FAILED: running image changed after snapshot: $service" >&2
      return 1
    fi
  done
}

write_rollback_images() {
  printf '%s' "$ROLLBACK_IMAGE_ROWS" | python3 -c '
import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
inventory = {}
for line in sys.stdin:
    service, image, reference, head = line.rstrip("\n").split("\t")
    if not re.fullmatch(r"[a-z0-9-]+", service) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise SystemExit("invalid rollback image inventory")
    inventory[service] = {"image_id": image, "reference": reference, "database_head": head}
if not inventory:
    raise SystemExit("empty rollback image inventory")
(root / "running-images-before.json").write_text(json.dumps(inventory, sort_keys=True) + "\n")
(root / "rollback-images.json").write_text(json.dumps({"services": {
    service: {"image": row["image_id"]} for service, row in inventory.items()
}}, sort_keys=True) + "\n")
' "$BACKUP"
  # stable 等标签可能随后漂移；保留发布回滚锚点，避免旧镜像失去引用。
  local service
  for service in "${ROLLBACK_SERVICES[@]}"; do
    docker image tag "${ROLLBACK_IMAGE_IDS[$service]}" "video-replica-rollback:$SHORT_SHA-$STAMP-$service"
  done
}

resolve_build_base_image() {
  local id_file="$ROOT/build-base-image.id"
  BUILD_BASE_IMAGE_REFERENCE="${VIDEO_REPLICA_BUILD_BASE_IMAGE:-$OLD_IMAGE}"
  # 运行镜像可能落后于目标依赖，主机只接受已验证的不可变镜像 ID。
  if [[ -z "${VIDEO_REPLICA_BUILD_BASE_IMAGE:-}" && ( -e "$id_file" || -L "$id_file" ) ]]; then
    [[ -f "$id_file" && ! -L "$id_file" ]] || {
      echo "PRECHECK_FAILED: 构建基底配置必须是普通文件：$id_file" >&2
      return 1
    }
    BUILD_BASE_IMAGE_REFERENCE=$(python3 -c '
import re
import sys
from pathlib import Path

with Path(sys.argv[1]).open("rb") as stream:
    data = stream.read(len(b"sha256:") + 64 + 2)
if not re.fullmatch(rb"sha256:[0-9a-f]{64}\n?", data):
    raise SystemExit("PRECHECK_FAILED: build-base-image.id 必须仅包含一行完整镜像 ID")
print(data.decode().strip())
' "$id_file") || return 1
  fi
  BUILD_BASE_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$BUILD_BASE_IMAGE_REFERENCE") || return 1
  [[ "$BUILD_BASE_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  if [[ "$BUILD_BASE_IMAGE_REFERENCE" =~ ^sha256:[0-9a-f]{64}$ &&
        "$BUILD_BASE_IMAGE_REFERENCE" != "$BUILD_BASE_IMAGE_ID" ]]; then
    echo "PRECHECK_FAILED: 构建基底镜像 ID 与实际镜像不一致" >&2
    return 1
  fi
  BUILD_BASE_IMAGE_USER=$(docker image inspect -f '{{.Config.User}}' "$BUILD_BASE_IMAGE_ID") || return 1
  [[ -z "$BUILD_BASE_IMAGE_USER" || "$BUILD_BASE_IMAGE_USER" =~ ^[A-Za-z0-9_.:-]+$ ]] || return 1
  BUILD_BASE_IMAGE="video-replica-rollback:$SHORT_SHA-$STAMP-build-base"
}

pin_build_base_image() {
  # BuildKit 的 FROM 不识别本地镜像 ID；命名锚点必须固定到已校验的 ID。
  docker image tag "$BUILD_BASE_IMAGE_ID" "$BUILD_BASE_IMAGE"
  [[ "$(docker image inspect -f '{{.Id}}' "$BUILD_BASE_IMAGE")" == "$BUILD_BASE_IMAGE_ID" ]]
  python3 - "$BACKUP/build-base-image.json" "$BUILD_BASE_IMAGE_REFERENCE" "$BUILD_BASE_IMAGE_ID" "$BUILD_BASE_IMAGE" <<'PY'
import json
import sys
from pathlib import Path

Path(sys.argv[1]).write_text(json.dumps(dict(zip(
    ("reference", "image_id", "anchor"), sys.argv[2:], strict=True
))) + "\n")
PY
}

mkdir -p "$ROOT"
exec > >(tee -a "$LOG") 2>&1

mark() {
  printf '%s\n' "$1" > "$STATUS"
}

wait_ready() {
  local service="$1"
  for _ in $(seq 1 90); do
    local cid state
    cid=$(compose ps -q "$service")
    if [[ -n "$cid" ]]; then
      state=$(timeout -k 10s 30s docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")
      if [[ "$state" == "healthy" || "$state" == "running" ]]; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

# 只接受唯一修订。多行结果即使最后一行正确也必须拒绝。
single_head() {
  local output="$1" pattern='^([a-zA-Z0-9_]+) \(head\)( \(mergepoint\))?$'
  [[ "$output" =~ $pattern ]] || return 1
  printf '%s\n' "${BASH_REMATCH[1]}"
}

database_head() {
  compose exec -T db sh -lc \
    'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "
      SELECT version_num FROM alembic_version WHERE (SELECT count(*) FROM alembic_version) = 1"'
}

customer_env_path() {
  compose config --format json --no-env-resolution | python3 -c '
import json, os, sys
services = json.load(sys.stdin)["services"]
paths = set()
for name in sys.argv[1:]:
    files = services[name].get("env_file", [])
    if len(files) != 1:
        sys.exit("PRECHECK_FAILED: expected one application env file")
    entry = files[0]
    paths.add(entry["path"] if isinstance(entry, dict) else entry)
if len(paths) != 1 or not os.path.isabs(next(iter(paths))):
    sys.exit("PRECHECK_FAILED: expected one absolute application env path")
print(paths.pop())
' "${IMAGE_SERVICES[@]}"
}

environment_state() {
  # Compose 的 shell 插值、env_file 和 service.environment 均可能覆盖源文件。
  # 只保留摘要，避免输出已解析的密钥。
  [[ "$(customer_env_path)" == "$CUSTOMER_ENV" ]] || return 1
  sha256sum "$COMPOSE_ENV" "$CUSTOMER_ENV" || return 1
  compose config --format json | python3 -c '
import hashlib, json, sys
config = json.load(sys.stdin)
services = config["services"]
env = {name: services[name]["environment"] for name in sys.argv[1:]}
targets = {env[name].get("VIDEO_REPLICA_DATABASE_URL") for name in sys.argv[2:]}
if len(targets) != 1 or not next(iter(targets)):
    sys.exit("PRECHECK_FAILED: application database targets differ or are missing")
print(hashlib.sha256(json.dumps([config["name"], env], sort_keys=True).encode()).hexdigest())
' db "${IMAGE_SERVICES[@]}"
}

verify_environment() {
  local current
  current=$(environment_state) || return 1
  [[ "$current" == "$ENVIRONMENT_BEFORE" ]] || {
    echo "PRECHECK_FAILED: application or compose environment changed" >&2
    return 1
  }
}

DATABASE_ID_SQL="SELECT current_database(), oid, extract(epoch from pg_postmaster_start_time()) FROM pg_database WHERE datname = current_database()"
database_identity() {
  compose exec -T db sh -lc \
    'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "$1"' sh "$DATABASE_ID_SQL"
}

verify_migration_target() {
  # 在执行迁移的同一容器中，用应用实际 DSN 对照备份库及其唯一旧修订。
  compose run --rm --no-deps --pull never -T "$MIGRATION_SERVICE" \
    sh -lc 'cd /opt/video-replica/server && python -c "$1" "$2" "$3" "$4" &&
      PGOPTIONS="${PGOPTIONS:+$PGOPTIONS }-c lock_timeout=${VIDEO_REPLICA_MIGRATION_LOCK_TIMEOUT:-5s}" alembic upgrade head' \
    sh '
import sys
import psycopg
from app.db_pg import resolve_database_config, validate_customer_production
try:
    config = resolve_database_config()
    validate_customer_production(config)
    with psycopg.connect(config.dsn, connect_timeout=10) as connection:
        identity = connection.execute(sys.argv[1]).fetchone()
        heads = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        if "|".join(map(str, identity)) != sys.argv[2] or heads != [(sys.argv[3],)]:
            raise ValueError("target mismatch")
except Exception:
    sys.exit("PRECHECK_FAILED: migration target identity or revision mismatch")
' "$DATABASE_ID_SQL" "$DB_IDENTITY" "$CURRENT_HEAD_BEFORE"
}

require_database_head() {
  local actual
  actual=$(database_head) || return 1
  [[ "$actual" == "$1" ]] || {
    echo "HEAD_CHECK_FAILED: expected $1" >&2
    return 1
  }
}

verify_stopped() {
  local ids cid status db
  ids=$(compose ps --all -q) || return 1
  [[ -n "$ids" ]] || return 1
  for cid in $ids; do
    [[ "$cid" == "$DB_CONTAINER" ]] && continue
    status=$(timeout -k 10s 30s docker inspect -f '{{.State.Status}} {{.HostConfig.RestartPolicy.Name}}' "$cid") || return 1
    if [[ "$status" != "exited unless-stopped" && "$status" != "exited no" ]]; then
      echo "STOP_CHECK_FAILED: $cid $status" >&2
      return 1
    fi
  done
  db=$(compose ps -q db) || return 1
  [[ "$db" == "$DB_CONTAINER" ]]
}

verify_quiescence() {
  local connections
  verify_stopped || return 1
  connections=$(compose exec -T db sh -lc \
    'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "
      SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
        AND backend_type = '\''client backend'\'' AND pid <> pg_backend_pid()
      UNION ALL
      SELECT count(*) FROM pg_prepared_xacts WHERE database = current_database()"') || return 1
  [[ "$connections" == $'0\n0' ]] || {
    echo "STOP_CHECK_FAILED: active or idle clients / prepared transactions remain" >&2
    return 1
  }
}

check_local_backup() {
  local phase="$1" sql="$SCRIPT_DIR/postgres" result="$BACKUP/billing-$1.txt"
  mark "CHECK_$phase"
  [[ -n "$CURRENT_HEAD_BEFORE" && "$CURRENT_HEAD_BEFORE" == "$IMAGE_DB_HEAD" ]] || {
    echo "CHECK_FAILED: 本机备份自动核账仅支持数据库修订不变的发布" >&2
    return 1
  }
  # 三份 SQL 只读。保留项与独立基线比对，不能用当轮现场数据给自己放行。
  cat "$sql/admin-billing-preflight.sql" "$sql/admin-billing-postflight.sql" \
      "$sql/incremental-billing.sql" |
    compose exec -T db sh -lc \
      'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$result" || return 1
  awk -F '|' -v baseline="$LOCAL_BASELINE" '
    NF != 2 || seen[$1]++ { exit 1 }
    $1 == "baseline" { if ("x" $2 != "x" baseline) exit 1; next }
    $1 == "facts" { if (length($2) != 64 || $2 ~ /[^0-9a-f]/) exit 1; next }
    $1 !~ /^[a-z][a-z0-9_]*$/ || $2 !~ /^[0-9]+$/ { exit 1 }
    $2 != 0 && $1 !~ /^(billing_without_user|legacy_consumption_rows|source_kind_present|rewrite_binding_present|terminal_unresolved_total)$/ {
      print "CHECK_FAILED: " $1 " = " $2 > "/dev/stderr"; exit 1
    }
    END {
      # 25 项前检、15 项后检和 5 项增量检查。缺失关键项时不得拿其他计数补足。
      if (NR != 45 || !seen["baseline"] || !seen["facts"] || !seen["unsafe_pending"] || !seen["payment_mismatch"] ||
          !seen["invalid_indexes"] || !seen["wallet_available_difference_review_opening"] ||
          !seen["wallet_reserved_difference_review_opening"] || !seen["pending_unresolved_total"] ||
          !seen["billing_without_user"] || !seen["legacy_consumption_rows"] ||
          !seen["terminal_unresolved_total"]) exit 1
    }
  ' "$result" || {
    echo "CHECK_FAILED: $phase 账务、索引或保留项基线异常，详见 $result" >&2
    return 1
  }
  if [[ "$phase" == POST ]]; then
    cmp -- "$BACKUP/billing-PRE.txt" "$result" || {
      echo "CHECK_FAILED: 停写后账务或任务发生变化" >&2
      return 1
    }
  fi
}

confirm_phase() {
  local phase="$1" answer file deadline
  if [[ -n "${LOCAL_BASELINE:-}" ]]; then
    check_local_backup "$phase"
    return
  fi
  mark "WAIT_$phase"
  printf 'MAINTENANCE phase=%s sha=%s backup=%s old=%s target=%s\n' \
    "$phase" "$RELEASE_SHA" "$BACKUP" "$CURRENT_HEAD_BEFORE" "$IMAGE_DB_HEAD"
  printf 'Complete the checks in deploy/customer/README.md, then enter "%s %s" within 30 minutes.\n' "$phase" "$RELEASE_SHA"
  if [[ "$CONFIRM_FILES" == 1 ]]; then
    # Each confirmation path exists only after its own checks become available.
    file=$(mktemp -d "$BACKUP/confirm-$phase.XXXXXXXX")
    file+=/approved
    printf 'Submit the confirmation atomically to %s\n' "$file"
    deadline=$((SECONDS + 1800))
    while [[ ! -e "$file" && "$SECONDS" -lt "$deadline" ]]; do sleep 2; done
    [[ "$SECONDS" -lt "$deadline" && -f "$file" && -O "$file" && ! -L "$file" ]] || return 1
    answer=$(cat "$file")
  else
    read -r -t 1800 answer </dev/tty
  fi
  [[ "$answer" == "$phase $RELEASE_SHA" ]] || return 1
  printf 'CONFIRMED phase=%s sha=%s\n' "$phase" "$RELEASE_SHA"
}

on_exit() {
  local code="$1"
  trap - EXIT
  if [[ "$code" == 0 || "$CUTOVER_STARTED" == 0 ]]; then
    return
  fi
  # 迁移可能已提交，启动也可能已写入新事实。只停应用，保留现场供核对。
  printf 'CUTOVER_FAILED exit=%s backup=%s; keep maintenance active\n' "$code" "$BACKUP" >&2
  if compose stop "${IMAGE_SERVICES[@]}" && verify_stopped; then
    mark FAILED_MAINTENANCE
  else
    mark FAILED_STOP_UNCONFIRMED
  fi
}
trap 'on_exit "$?"' EXIT
trap 'exit 130' HUP INT TERM

require_command() {
  command -v "$1" >/dev/null || {
    echo "PRECHECK_FAILED: missing required command: $1" >&2
    exit 1
  }
}

dependency_manifest_hash() {
  python3 -c '
import hashlib
import json
import sys
import tomllib

path = sys.argv[1]
format_path = sys.argv[2]
stream = sys.stdin.buffer if path == "-" else open(path, "rb")
with stream:
    document = tomllib.load(stream)
if format_path.endswith("pyproject.toml"):
    project = document["project"]
    manifest = {
        "requires-python": project["requires-python"],
        "dependencies": project.get("dependencies", []),
        "optional-dependencies": project.get("optional-dependencies", {}),
    }
else:
    manifest = {key: value for key, value in document.items() if key != "package"}
    manifest["package"] = [
        package for package in document.get("package", [])
        if package["name"] != "video-replica-api"
    ]
print(hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
' "$1" "$2"
}

# 全局 umask 077 保护配置和备份。只有新建的静态副本需要公开，
# 不继承 Git 检出文件的私有权限、ACL 或链接，也不对源目录递归 chmod。
static_manifest() {
  python3 - "$@" <<'PY'
import hashlib
import json
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
stage = Path(sys.argv[2]) if len(sys.argv) == 3 else None
files = {}


def visit(path):
    relative = path.relative_to(root)
    info = path.lstat()
    directory = stat.S_ISDIR(info.st_mode)
    regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if path == root and not directory:
        sys.exit(f"静态制品根目录无效 {path}")
    if path.name.startswith(".") or not (directory or regular):
        sys.exit(f"静态制品包含隐藏文件、链接或特殊文件 {path}")
    mode = 0o755 if directory else 0o644
    if stage is not None:
        target = stage / relative
        if directory:
            target.mkdir()
        else:
            shutil.copyfile(path, target)
        target.chmod(mode)
    elif stat.S_IMODE(info.st_mode) != mode:
        sys.exit(f"静态资源权限异常 {path}，期望 {mode:04o}，实际 {stat.S_IMODE(info.st_mode):04o}")
    if directory:
        for child in path.iterdir():
            visit(child)
    else:
        with path.open("rb") as stream:
            files[str(relative)] = hashlib.file_digest(stream, "sha256").hexdigest()


visit(root)
print(json.dumps(files, sort_keys=True))
PY
}

entry_asset() {
  local site="$1" asset
  if [[ ! -f "$site/index.html" || ! -s "$site/index.html" || ! -d "$site/assets" ]] ||
     ! asset=$(grep -oE 'assets/[[:alnum:]_.-]+\.js' "$site/index.html" | head -n 1) ||
     [[ -z "$asset" || ! -f "$site/$asset" || ! -s "$site/$asset" ]]; then
    echo "静态制品缺少有效首页或入口脚本 $site" >&2
    exit 1
  fi
  printf '%s\n' "$asset"
}

check_static_sites() {
  local customer admin
  [[ -d "$SITE" && ! -L "$SITE" && ! -L "$ADMIN_SITE" && ( ! -e "$ADMIN_SITE" || -d "$ADMIN_SITE" ) ]] || {
    echo "静态站点目录无效或为链接，停止发布" >&2
    exit 1
  }
  customer=$(static_manifest "$1")
  admin=$(static_manifest "$2")
  [[ "$customer" == "$CUSTOMER_MANIFEST" && "$admin" == "$ADMIN_MANIFEST" ]] || {
    echo "静态资源清单与构建产物不一致，请检查 $1 和 $2" >&2
    exit 1
  }
}

# nginx 可能给不可读的图标返回 200 和首页。按清单验证每个响应，包括两个入口。
verify_public_static() {
  printf '%s\n' "$CUSTOMER_MANIFEST" "$ADMIN_MANIFEST" | timeout 90s python3 -c '
import hashlib
import http.client
import json
import sys
from urllib.parse import quote, urlsplit

origin = urlsplit(sys.argv[1])
connection = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
client = connection(origin.netloc, timeout=15)
for prefix, index in [("/", "/customer"), ("/admin/", "/admin/")]:
    files = json.loads(sys.stdin.readline())
    for name, digest in files.items():
        path = index if name == "index.html" else prefix + quote(name)
        try:
            url = path + "?release=" + sys.argv[2]
            client.request("GET", url, headers={"Cache-Control": "no-cache"})
            with client.getresponse() as response:
                if response.status != 200:
                    sys.exit(f"静态资源请求失败 {path} HTTP {response.status}")
                if hashlib.file_digest(response, "sha256").hexdigest() != digest:
                    sys.exit(f"静态资源内容不符 {path}，请检查权限和首页回退")
        except (OSError, http.client.HTTPException) as exc:
            sys.exit(f"静态资源请求异常 {path} {exc}")
    print(f"静态资源核验通过 {prefix} {len(files)} 个文件")
client.close()
' "$PUBLIC_ORIGIN" "$SHORT_SHA"
}

cd "$ROOT"
mark PREFLIGHT
for command in git docker curl python3 flock timeout mktemp; do
  require_command "$command"
done
exec 9>"$ROOT/deploy.lock"
flock -n 9 || { echo "PRECHECK_FAILED: another rollout is running" >&2; exit 1; }
[[ -f "$COMPOSE" && -r "$COMPOSE_ENV" && -d "$SITE" ]]
[[ ! -e "$BUILD_CTX" && ! -e "$STAGE_SITE" && ! -e "$STAGE_ADMIN_SITE" && ! -e "$BACKUP" ]]
[[ ! -L "$STAGE_SITE" && ! -L "$STAGE_ADMIN_SITE" ]]
[[ "$(df -Pk "$ROOT" | awk 'NR == 2 {print $4}')" -gt 4194304 ]]
compose config --quiet
configured=$(compose config --services)
mapfile -t CONFIGURED_SERVICES <<< "$configured"
for service in "${REQUIRED_SERVICES[@]}"; do
  printf '%s\n' "${CONFIGURED_SERVICES[@]}" | grep -Fxq "$service" || {
    echo "PRECHECK_FAILED: compose is missing required service: $service" >&2
    exit 1
  }
done
for service in "${OPTIONAL_SERVICES[@]}"; do
  if printf '%s\n' "${CONFIGURED_SERVICES[@]}" | grep -Fxq "$service"; then
    SERVICES+=("$service")
    WORKER_SERVICES+=("$service")
  fi
done
MIGRATION_SERVICE=api-1
IMAGE_SERVICES=("${SERVICES[@]}")
if printf '%s\n' "${CONFIGURED_SERVICES[@]}" | grep -Fxq migrate; then
  IMAGE_SERVICES+=(migrate)
  MIGRATION_SERVICE=migrate
fi
CUSTOMER_ENV=$(customer_env_path)
[[ -f "$CUSTOMER_ENV" && -r "$CUSTOMER_ENV" ]]
ENVIRONMENT_BEFORE=$(environment_state)
snapshot_running_images
curl -fsS --max-time 20 "$PUBLIC_ORIGIN/health?preflight=$STAMP" >/dev/null
id "$SERVICE_USER" >/dev/null
docker image inspect "$NODE_BUILD_IMAGE" >/dev/null 2>&1 || docker pull "$NODE_BUILD_IMAGE"
docker run --rm --entrypoint node "$NODE_BUILD_IMAGE" -e \
  'process.exit(Number(process.versions.node.split(".")[0]) >= 24 ? 0 : 1)'

if [[ ! -d "$SOURCE/.git" ]]; then
  mkdir -p "$SOURCE"
  git -C "$SOURCE" init --quiet
  git -C "$SOURCE" remote add origin "$REPO_URL"
fi
[[ "$(git -C "$SOURCE" remote get-url origin)" == "$REPO_URL" ]]
git -C "$SOURCE" fetch --depth=1 origin "$RELEASE_SHA"
git -C "$SOURCE" checkout --detach --force FETCH_HEAD
[[ "$(git -C "$SOURCE" rev-parse HEAD)" == "$RELEASE_SHA" ]]
git -C "$SOURCE" diff --quiet
[[ -z "$(git -C "$SOURCE" status --porcelain)" ]]
RELEASE_TREE=$(git -C "$SOURCE" rev-parse 'HEAD^{tree}')

python3 "$SOURCE/scripts/customer_release_preflight.py" \
  --env-file "$CUSTOMER_ENV" \
  --service-user "$SERVICE_USER"
docker run --rm -v "$SOURCE:/workspace" -w /workspace \
  -e "VITE_API_BASE_URL=$PUBLIC_ORIGIN" \
  -e "VITE_CLOUD_ADMIN_ORIGIN=$PUBLIC_ORIGIN" "$NODE_BUILD_IMAGE" sh -lc \
  'npm ci --ignore-scripts && npm run build:all && npm run verify:customer-bundle'
# 在停写前重新读取两站暂存文件，避免在迁移后才发现制品不可用。
[[ ! -L "$SOURCE/client" ]]
CUSTOMER_MANIFEST=$(static_manifest "$SOURCE/client/dist" "$STAGE_SITE")
ADMIN_MANIFEST=$(static_manifest "$SOURCE/client/dist-admin" "$STAGE_ADMIN_SITE")
check_static_sites "$STAGE_SITE" "$STAGE_ADMIN_SITE"
EXPECTED_ASSET=$(entry_asset "$STAGE_SITE")
EXPECTED_ADMIN_ASSET=$(entry_asset "$STAGE_ADMIN_SITE")

API_CONTAINER=$(compose ps -q api-1)
DB_CONTAINER=$(compose ps -q db)
[[ -n "$API_CONTAINER" && -n "$DB_CONTAINER" ]]
OLD_IMAGE_USER=$(docker image inspect -f '{{.Config.User}}' "$OLD_IMAGE")
[[ -n "$OLD_IMAGE_DB_HEAD" ]]
[[ -z "$OLD_IMAGE_USER" || "$OLD_IMAGE_USER" =~ ^[A-Za-z0-9_.:-]+$ ]]
resolve_build_base_image
for dependency_file in server/pyproject.toml server/uv.lock; do
  source_hash=$(dependency_manifest_hash "$SOURCE/$dependency_file" "$dependency_file")
  image_hash=$(docker run --rm --entrypoint sh "$BUILD_BASE_IMAGE_ID" -c 'cat "$1"' sh "/opt/video-replica/$dependency_file" | dependency_manifest_hash - "$dependency_file")
  [[ "$source_hash" == "$image_hash" ]] || {
    echo "PRECHECK_FAILED: Python dependency change requires a base-image release: $dependency_file" >&2
    exit 1
  }
done
HEADS_OUTPUT=$(docker run --rm -v "$SOURCE/server:/source:ro" --entrypoint sh "$BUILD_BASE_IMAGE_ID" -lc \
  'cd /source && alembic heads')
EXPECTED_DB_HEAD=$(single_head "$HEADS_OUTPUT")
CURRENT_HEAD_BEFORE=$(database_head)
DB_IDENTITY=$(database_identity)
[[ -n "$DB_IDENTITY" ]]
[[ "$CURRENT_HEAD_BEFORE" =~ ^[a-zA-Z0-9_]+$ && "$CURRENT_HEAD_BEFORE" == "$OLD_IMAGE_DB_HEAD" ]] || {
  echo "PRECHECK_FAILED: database must have exactly the running image revision" >&2
  exit 1
}

mark BACKUP
mkdir -p "$ROOT/backups"
mkdir -m 0700 "$BACKUP"
cp -a "$COMPOSE" "$BACKUP/compose-before.yaml"
if [[ -f "$IMAGE_OVERRIDE" ]]; then
  cp -a "$IMAGE_OVERRIDE" "$BACKUP/image-before.json"
fi
write_rollback_images
pin_build_base_image
# CW-032: pin the exact topology artifact this release rolled out with.
sha256sum "$COMPOSE" > "$BACKUP/compose.sha256"
printf '%s\n' "$OLD_IMAGE" > "$BACKUP/previous-image.txt"
printf '%s\n' "$RELEASE_SHA" > "$BACKUP/release-sha.txt"
printf '%s\n' "$RELEASE_TREE" > "$BACKUP/release-tree.txt"
compose ps > "$BACKUP/compose-before.txt"
tar -czf "$BACKUP/site-before.tar.gz" -C "$SITE" .
# CW-019: archive the admin artifact as well. Absent on the first release that
# introduces dist-admin; only an existing site can be restored.
if [[ -d "$ADMIN_SITE" ]]; then
  tar -czf "$BACKUP/admin-site-before.tar.gz" -C "$ADMIN_SITE" .
fi
printf '%s\n' "$CURRENT_HEAD_BEFORE" > "$BACKUP/database-revision-before.txt"
mark BUILD
mkdir -p "$BUILD_CTX/server" "$BUILD_CTX/scripts"
cp -a "$SOURCE/server/app" "$BUILD_CTX/server/app"
cp -a "$SOURCE/server/migrations" "$BUILD_CTX/server/migrations"
cp -a "$SOURCE/server/alembic.ini" "$BUILD_CTX/server/alembic.ini"
cp -a "$SOURCE/scripts/customer_release_preflight.py" "$BUILD_CTX/scripts/customer_release_preflight.py"
# CW-060 / PG-09: historical SQLite operator tooling never ships to customers.
# server/app/backup.py belongs to the isolated operator package and the
# legacy import/reconcile CLIs live only under server/scripts/ (never copied
# above); fail closed if either ever leaks into the customer build context.
rm -f "$BUILD_CTX/server/app/backup.py"
for forbidden_operator_path in server/app/backup.py server/scripts; do
  [[ ! -e "$BUILD_CTX/$forbidden_operator_path" ]] || {
    echo "PRECHECK_FAILED: historical SQLite tooling in the customer build context: $forbidden_operator_path" >&2
    exit 1
  }
done
{
  printf 'FROM %s\n' "$BUILD_BASE_IMAGE"
  cat <<'DOCKERFILE'
USER root
RUN rm -rf /opt/video-replica/server/app /opt/video-replica/server/migrations /opt/video-replica/server/scripts
COPY server/app /opt/video-replica/server/app
COPY server/migrations /opt/video-replica/server/migrations
COPY server/alembic.ini /opt/video-replica/server/alembic.ini
COPY scripts/customer_release_preflight.py /opt/video-replica/scripts/customer_release_preflight.py
RUN command -v ffmpeg \
    && command -v ffprobe \
    && command -v node \
    && chmod 0755 /opt/video-replica/scripts/customer_release_preflight.py \
    && python -m compileall -q /opt/video-replica/server/app /opt/video-replica/server/migrations \
    && cd /opt/video-replica/server \
    && python -c "import app.main, app.admin_customer_routes, app.customer_fence, app.generation_worker, app.publish_worker" \
    && ! test -e /opt/video-replica/server/app/backup.py \
    && ! test -e /opt/video-replica/server/scripts/sqlite_to_postgres.py \
    && ! test -e /opt/video-replica/server/scripts/reconcile_customer_billing.py \
    && python -c "import pathlib, sys; forbidden = {'backup.py', 'sqlite_to_postgres.py', 'reconcile_customer_billing.py'}; found = [str(p) for p in pathlib.Path('/opt/video-replica/server').rglob('*') if p.is_file() and p.name in forbidden]; sys.exit('historical SQLite tooling in the customer image: ' + repr(found) if found else 0)"
DOCKERFILE
  if [[ -n "$BUILD_BASE_IMAGE_USER" ]]; then
    printf 'USER %s\n' "$BUILD_BASE_IMAGE_USER"
  fi
} > "$BUILD_CTX/Dockerfile"

[[ "$(docker image inspect -f '{{.Id}}' "$BUILD_BASE_IMAGE")" == "$BUILD_BASE_IMAGE_ID" ]]
docker build \
  --label "org.opencontainers.image.revision=$RELEASE_SHA" \
  --label "org.opencontainers.image.source-tree=$RELEASE_TREE" \
  --label "video-replica.database-head=$EXPECTED_DB_HEAD" \
  -t "$NEW_IMAGE" \
  "$BUILD_CTX"
NEW_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$NEW_IMAGE")
[[ "$NEW_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$NEW_IMAGE_ID")" == "$RELEASE_SHA" ]]
HEADS_OUTPUT=$(docker run --rm --entrypoint sh "$NEW_IMAGE_ID" -lc 'cd /opt/video-replica/server && alembic heads')
IMAGE_DB_HEAD=$(single_head "$HEADS_OUTPUT")
[[ "$IMAGE_DB_HEAD" == "$EXPECTED_DB_HEAD" ]]
if [[ -n "$LOCAL_BASELINE" ]]; then
  check_local_backup LIVE
fi

# 构建期间发生其他发布时，不以过期快照覆盖或回滚新的线上版本。
verify_running_image_snapshot
sha256sum --check "$BACKUP/compose.sha256"
if [[ -f "$BACKUP/image-before.json" ]]; then
  cmp -- "$BACKUP/image-before.json" "$IMAGE_OVERRIDE"
else
  [[ ! -e "$IMAGE_OVERRIDE" ]]
fi
verify_environment
check_static_sites "$STAGE_SITE" "$STAGE_ADMIN_SITE"
mark STOP_WRITERS
CUTOVER_STARTED=1
compose stop "${IMAGE_SERVICES[@]}"
verify_quiescence
require_database_head "$CURRENT_HEAD_BEFORE"
[[ "$(database_identity)" == "$DB_IDENTITY" ]]
mark BACKUP_DATABASE
compose exec -T db sh -lc \
  'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$BACKUP/database-before.dump"
[[ -s "$BACKUP/database-before.dump" ]]
timeout -k 10s 360s docker exec -i "$DB_CONTAINER" pg_restore --list < "$BACKUP/database-before.dump" >/dev/null
if [[ -n "${LOCAL_BASELINE:-}" ]]; then
  timeout -k 10s 360s docker exec -i "$DB_CONTAINER" pg_restore --exit-on-error --file=/dev/null < "$BACKUP/database-before.dump"
fi
sha256sum "$BACKUP/site-before.tar.gz" "$BACKUP/database-before.dump" > "$BACKUP/BACKUP-SHA256SUMS"
sha256sum "$BACKUP/running-images-before.json" "$BACKUP/rollback-images.json" "$BACKUP/build-base-image.json" >> "$BACKUP/BACKUP-SHA256SUMS"
if [[ -s "$BACKUP/admin-site-before.tar.gz" ]]; then
  sha256sum "$BACKUP/admin-site-before.tar.gz" >> "$BACKUP/BACKUP-SHA256SUMS"
fi

confirm_phase PRE
verify_quiescence
verify_environment
require_database_head "$CURRENT_HEAD_BEFORE"
[[ "$(database_identity)" == "$DB_IDENTITY" ]]
sha256sum --check "$BACKUP/compose.sha256" "$BACKUP/BACKUP-SHA256SUMS"
write_image_override "$IMAGE_OVERRIDE" "$NEW_IMAGE_ID" "${IMAGE_SERVICES[@]}"
sha256sum "$IMAGE_OVERRIDE" > "$BACKUP/override.sha256"
compose config --quiet
mark MIGRATE
# DDL 排队会阻塞后续请求，保留锁等待上限；超时后不得推断事务结果。
verify_migration_target
CURRENT_DB_HEAD=$(database_head)
[[ "$CURRENT_DB_HEAD" == "$IMAGE_DB_HEAD" ]]
CURRENT_OUTPUT=$(compose run --rm --no-deps --pull never -T "$MIGRATION_SERVICE" \
  sh -lc 'cd /opt/video-replica/server && alembic current')
[[ "$(single_head "$CURRENT_OUTPUT")" == "$IMAGE_DB_HEAD" ]]
verify_quiescence
confirm_phase POST
if [[ -n "${LOCAL_BASELINE:-}" ]]; then
  sha256sum --check "$BACKUP/BACKUP-SHA256SUMS"
fi
verify_quiescence
verify_environment
[[ "$(database_identity)" == "$DB_IDENTITY" ]]
require_database_head "$IMAGE_DB_HEAD"
sha256sum --check "$BACKUP/compose.sha256" "$BACKUP/override.sha256"
compose config --quiet

mark ROLL_API
for service in api-1 api-2; do
  mark "ROLLING_$service"
  compose up -d --no-deps --pull never --force-recreate "$service"
  wait_ready "$service"
done

mark ROLL_WORKERS
for service in "${WORKER_SERVICES[@]}"; do
  mark "ROLLING_$service"
  compose up -d --no-deps --pull never --force-recreate "$service"
  wait_ready "$service"
done

require_database_head "$IMAGE_DB_HEAD"

mark SITE
check_static_sites "$STAGE_SITE" "$STAGE_ADMIN_SITE"
find "$SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$STAGE_SITE"/. "$SITE"/
# CW-019: replace the admin artifact immediately after the customer one, both from
# staging dirs built out of the same $RELEASE_SHA. Nginx serves /admin/ from
# $ADMIN_SITE, so leaving it on the previous SHA would mix two releases.
mkdir -p "$ADMIN_SITE"
find "$ADMIN_SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$STAGE_ADMIN_SITE"/. "$ADMIN_SITE"/
check_static_sites "$SITE" "$ADMIN_SITE"

mark VERIFY
for service in "${SERVICES[@]}"; do
  cid=$(compose ps -q "$service")
  [[ -n "$cid" ]]
  [[ "$(timeout -k 10s 30s docker inspect -f '{{.Image}}' "$cid")" == "$NEW_IMAGE_ID" ]]
  [[ "$(timeout -k 10s 30s docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$cid")" == "$RELEASE_SHA" ]]
done
# 容器 running 不等于应用已能服务：uvicorn 启动窗口内 nginx 一律回 502，单次
# curl 会把健康的新版本误判成失败（2026-10-04 62f6214 发版连续两次
# 因此回滚）。轮询至多 5 分钟，每次失败留一条 HEALTH_RETRY 日志便于定位。
for _health_attempt in $(seq 1 30); do
  curl -fsS --max-time 10 "$PUBLIC_ORIGIN/health?release=$SHORT_SHA" >/dev/null && break
  echo "HEALTH_RETRY_${_health_attempt}"
  sleep 10
done
curl -fsS --max-time 10 "$PUBLIC_ORIGIN/health?release=$SHORT_SHA" >/dev/null
verify_public_static
compose exec -T api-1 sh -lc \
  "cd /opt/video-replica/server && python -c 'from app.main import app; assert \"/api/control/customer-sessions/live\" in app.openapi()[\"paths\"]'"

if [[ -n "${LOCAL_BASELINE:-}" ]]; then
  check_local_backup VERIFY
fi
mark SUCCESS
trap - EXIT HUP INT TERM
printf 'DEPLOYED=%s\nRELEASE_SHA=%s\nRELEASE_TREE=%s\nPREVIOUS_IMAGE=%s\nNEW_IMAGE=%s\nDATABASE_HEAD_BEFORE=%s\nDATABASE_HEAD_AFTER=%s\nCLIENT_ASSET=%s\nADMIN_SITE=%s\nADMIN_ASSET=%s\nDATABASE_BACKUP=%s\n' \
  "$STAMP" "$RELEASE_SHA" "$RELEASE_TREE" "$OLD_IMAGE" "$NEW_IMAGE" \
  "$CURRENT_HEAD_BEFORE" "$CURRENT_DB_HEAD" "$EXPECTED_ASSET" \
  "$ADMIN_SITE" "$EXPECTED_ADMIN_ASSET" "$BACKUP/database-before.dump"
