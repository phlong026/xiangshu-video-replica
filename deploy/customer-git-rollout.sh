#!/usr/bin/env bash
# Deploy one audited Git commit to the existing customer stack.
set -Eeuo pipefail

usage() {
  echo "usage: $0 --commit <git-sha> [--executor <git-sha> --business-check <executable>]" >&2
  echo "       for retained T1200: add --retain-t1200-from <active-m2-git-sha>" >&2
  exit 2
}

RELEASE_SHA=""
EXECUTOR_SHA=""
BUSINESS_CHECK=""
RETAIN_FROM_SHA=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --commit)
      RELEASE_SHA="${2:-}"
      shift 2
      ;;
    --executor) EXECUTOR_SHA="${2:-}"; shift 2 ;;
    --business-check) BUSINESS_CHECK="${2:-}"; shift 2 ;;
    --retain-t1200-from) RETAIN_FROM_SHA="${2:-}"; shift 2 ;;
    *) usage ;;
  esac
done
[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]] || usage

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
# the VERIFY step below fails on purpose and the run rolls back.
ADMIN_SITE="${SITE}-admin"
# CW-032: the compose topology is a registered in-repo artifact
# (deploy/customer/compose.yaml — the single default delivery package), not an
# unregistered /opt/video-replica-candidate host file. Legacy hosts may still
# redirect via CUSTOMER_COMPOSE=, but no longer need to.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
EXECUTOR_PATH="$SCRIPT_DIR/${BASH_SOURCE[0]##*/}"
# Installed, reviewed topology is independent of the not-yet-fetched release.
COMPOSE="${CUSTOMER_COMPOSE:-$SCRIPT_DIR/customer/compose.yaml}"
COMPOSE_ENV="${CUSTOMER_COMPOSE_ENV:-/etc/video-replica/compose.env}"
IMAGE_OVERRIDE="$ROOT/app-image.override.json"
CUSTOMER_ENV="/etc/video-replica/customer.env"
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
NEW_IMAGE="video-replica-rehearsal-app:$SHORT_SHA-git"
REQUIRED_SERVICES=(api-1 api-2 worker-1 worker-2 worker-3 worker-4)
OPTIONAL_SERVICES=(worker-viral worker-publish)
WORKER_SERVICES=(worker-1 worker-2 worker-3 worker-4)
SERVICES=("${REQUIRED_SERVICES[@]}")
ROLLBACK_SERVICES=()
declare -A ROLLBACK_IMAGE_IDS=()
ROLLBACK_IMAGE_ROWS=""
ROLLBACK_PINNED=0
ROLLOUT_STARTED=0
IMAGE_SWITCHED=0
SITE_SWITCHED=0
M1_HEAD="20261208T1100_account_diagnosis_jobs"
M2_HEAD="20261208T1200_diagnosis_profile_corrections"
M1_SHA="ddfdc748feca12c4fceac0676f2b180a43037345"
BRIDGE_SHA="01440b81a30534985f2f8b59a887d355dde03932"
GUARDED_DIAGNOSIS=0
GUARDED_MUTATION=0
FROZEN_COMPOSE=""
umask 077

compose() {
  if [[ -n "${FROZEN_COMPOSE:-}" ]]; then
    # 已解析的配置只留在进程中，创建和故障恢复均不再读取可变 env_file。
    docker compose --env-file /dev/null --project-directory "$(dirname "$COMPOSE")" \
      -f - "$@" <<< "$FROZEN_COMPOSE"
    return
  fi
  local files=(-f "$COMPOSE")
  if [[ -f "$IMAGE_OVERRIDE" ]]; then
    files+=(-f "$IMAGE_OVERRIDE")
  fi
  if [[ "$ROLLBACK_PINNED" == "1" ]]; then
    files+=(-f "$BACKUP/rollback-images.json")
  fi
  docker compose --env-file "$COMPOSE_ENV" "${files[@]}" "$@"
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
    # 热修可能只发布 API；允许镜像不同，但未知或不同 schema 契约不能自动恢复。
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

verify_diagnosis_executor() {
  [[ "$EXECUTOR_SHA" =~ ^[0-9a-f]{40}$ &&
     "$(git -C "$SCRIPT_DIR" rev-parse HEAD)" == "$EXECUTOR_SHA" &&
     -f "$BUSINESS_CHECK" && -x "$BUSINESS_CHECK" && "$BUSINESS_CHECK" == /* ]] &&
    cmp -- "$EXECUTOR_PATH" <(git -C "$SCRIPT_DIR" show \
      "$EXECUTOR_SHA:deploy/customer-git-rollout.sh")
}

diagnosis_db_admin() {
  # 版本探针与归档共用已确认的容器、本地 socket 和库名，避免继承 libpq 路由。
  docker exec "$DB_CONTAINER" sh -c '
    case "$POSTGRES_DB" in ""|*=*|postgresql://*|postgres://*) exit 1 ;; esac
    test -n "$POSTGRES_USER" || exit 1
    tool=$1
    shift
    exec env -i PATH="$PATH" PGCONNECT_TIMEOUT=5 "$tool" \
      -h /var/run/postgresql -p 5432 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"
  ' sh "$@" 2>/dev/null
}

diagnosis_database_state() {
  local result
  if ! result=$(diagnosis_db_admin psql -X -v ON_ERROR_STOP=1 -Atqc "$DIAGNOSIS_STATE_SQL") ||
     [[ "$result" != "$DIAGNOSIS_DB_ID|"* || "$result" == *$'\n'* ]]; then
    echo "PRECHECK_FAILED: diagnosis control database identity or version check failed" >&2
    return 1
  fi
  printf '%s\n' "${result#*|}"
}

probe_diagnosis_role() {
  local service="$1" container="$2"
  shift 2
  local command=(sh -lc 'cd /opt/video-replica/server && exec python -c "$@"' sh
                 "$DIAGNOSIS_PROBE" "$DIAGNOSIS_DB_ID" "$@")
  if [[ -n "$container" ]]; then
    docker exec "$container" "${command[@]}" >/dev/null 2>&1 || return 1
  else
    compose run --rm -T --no-deps --pull never --entrypoint sh "$service" \
      "${command[@]:1}" >/dev/null 2>&1 || return 1
  fi
}

verify_diagnosis_roles() {
  local expected_sha="$1" expected_tree="$2" service cid image
  local expected_image="${3:-}"
  for service in "${SERVICES[@]}"; do
    cid=$(compose ps -q "$service") && [[ -n "$cid" ]] || return 1
    image=$(docker inspect -f '{{.Image}}' "$cid") || return 1
    if [[ "$image" != "${expected_image:-${ROLLBACK_IMAGE_IDS[$service]:-}}" ||
          "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" != "$expected_sha" ||
          "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.source-tree"}}' "$image")" != "$expected_tree" ]] ||
       ! docker inspect -f '{{json .Config.Env}}' "$cid" | python3 -c '
import hashlib, json, sys
env = dict(value.split("=", 1) for value in json.load(sys.stdin))
truthy = ("1", "true", "yes", "on")
if (env.get("VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED", "").strip().lower() in truthy
    or env.get("VIDEO_REPLICA_CUSTOMER_PRODUCTION", "").strip().lower() not in truthy
    or hashlib.sha256(env.get("VIDEO_REPLICA_DATABASE_URL", "").encode()).hexdigest() != sys.argv[1]):
    sys.exit(1)
' "$DIAGNOSIS_DSN_HASH"; then
      echo "PRECHECK_FAILED: unexpected diagnosis image or running environment: $service" >&2
      return 1
    fi
    probe_diagnosis_role "$service" "$cid" || {
      echo "PRECHECK_FAILED: diagnosis database identity mismatch for running role: $service" >&2
      return 1
    }
  done
}

freeze_diagnosis_compose() {
  compose config --format json 2>/dev/null | python3 -c '
import json, sys
from urllib.parse import unquote, urlsplit

config = json.load(sys.stdin)
database = config["services"]["db"]["environment"]["POSTGRES_DB"]
db_url = config["services"]["migrate"]["environment"].get("VIDEO_REPLICA_DATABASE_URL") or ""
try:
    dsn = urlsplit(db_url)
    valid_route = (dsn.scheme in ("postgresql", "postgres") and dsn.hostname == "db"
                   and dsn.port in (None, 5432) and unquote(dsn.path[1:]) == database)
except ValueError:
    valid_route = False
if not valid_route:
    sys.exit("PRECHECK_FAILED: diagnosis database is outside the reviewed Compose topology")
for name, service in config["services"].items():
    service.pop("env_file", None)
    if name in sys.argv[1:]:
        env = service.get("environment", {})
        truthy = ("1", "true", "yes", "on")
        if ((env.get("VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED") or "").strip().lower() in truthy
            or (env.get("VIDEO_REPLICA_CUSTOMER_PRODUCTION") or "").strip().lower() not in truthy
            or env.get("VIDEO_REPLICA_DATABASE_URL") != db_url):
            sys.exit("PRECHECK_FAILED: unexpected diagnosis create environment: " + name)

json.dump(config, sys.stdout)
' "${SERVICES[@]}" migrate
}

require_reviewed_diagnosis_heads() {
  local history="$1"
  # 单头不意味着可由旧桥恢复：诊断后继必须先冻结对应执行器及兼容桥。
  if [[ "$EXPECTED_DB_HEAD" != "$M1_HEAD" && "$EXPECTED_DB_HEAD" != "$M2_HEAD" ]] &&
     grep -Fwq -- "$M1_HEAD" <<< "$history"; then
    echo "PRECHECK_FAILED: diagnosis successor requires a reviewed rollout and compatible bridge" >&2
    return 1
  fi
  # 旧桥检出不含 T1200，只有原有受保护的保留库回退路线可例外。
  if ! grep -Fwq -- "$OLD_IMAGE_DB_HEAD" <<< "$history"; then
    if [[ "$RELEASE_SHA" != "$BRIDGE_SHA" || "$EXPECTED_DB_HEAD" != "$M1_HEAD" ||
          "$OLD_IMAGE_DB_HEAD" != "$M2_HEAD" ]]; then
      echo "PRECHECK_FAILED: running image database head is absent from release migration history" >&2
      return 1
    fi
  fi
}

require_guarded_diagnosis_route() {
  if [[ "$EXPECTED_DB_HEAD" != "$M2_HEAD" && "$CURRENT_HEAD_BEFORE" != "$M2_HEAD" &&
        "$RELEASE_SHA" != "$BRIDGE_SHA" && -z "$RETAIN_FROM_SHA$EXECUTOR_SHA$BUSINESS_CHECK" ]]; then
    return 0
  fi
  GUARDED_DIAGNOSIS=1
  verify_diagnosis_executor || {
    echo "PRECHECK_FAILED: use the exact reviewed diagnosis executor and an authorized business check" >&2
    return 1
  }
  if ! cmp -- "$COMPOSE" <(git -C "$SCRIPT_DIR" show "$EXECUTOR_SHA:deploy/customer/compose.yaml"); then
    echo "PRECHECK_FAILED: guarded diagnosis requires the reviewed Compose topology" >&2
    return 1
  fi
  # 从执行器固定提交读取探针，旧 M1/桥镜像也用同一段只读检查。
  DIAGNOSIS_PROBE=$(git -C "$SCRIPT_DIR" show \
    "$EXECUTOR_SHA:server/app/diagnosis_database_identity.py") || return 1
  local identity_sql state service source_schema=m1
  identity_sql=$(python3 -c "$DIAGNOSIS_PROBE" sql) || return 1
  DIAGNOSIS_STATE_SQL=$(python3 -c "$DIAGNOSIS_PROBE" state) || return 1
  DIAGNOSIS_DB_ID=$(diagnosis_db_admin psql -X -v ON_ERROR_STOP=1 -Atqc "$identity_sql") &&
    [[ "$DIAGNOSIS_DB_ID" =~ ^[0-9]+:[0-9]+:[0-9]+$ ]] || {
      echo "PRECHECK_FAILED: cannot identify the diagnosis control database" >&2
      return 1
    }
  state=$(diagnosis_database_state) || return 1
  CURRENT_HEAD_BEFORE="${state%%:*}"
  if [[ "$CURRENT_HEAD_BEFORE" == "$M2_HEAD" ]]; then
    source_schema=m2
  fi
  if [[ -n "$RETAIN_FROM_SHA" && "$RETAIN_FROM_SHA" =~ ^[0-9a-f]{40}$ &&
        "$RELEASE_SHA" == "$BRIDGE_SHA" && "$EXPECTED_DB_HEAD" == "$M1_HEAD" &&
        "$OLD_IMAGE_DB_HEAD" == "$M2_HEAD" && "$state" == "$M2_HEAD:true" ]]; then
    PREVIOUS_DIAGNOSIS_SHA="$RETAIN_FROM_SHA"
    RETAINED_SCHEMA=m2
  elif [[ -z "$RETAIN_FROM_SHA" && "$EXPECTED_DB_HEAD" == "$M2_HEAD" &&
          "$OLD_IMAGE_DB_HEAD" == "$M1_HEAD" &&
          ( "$state" == "$M1_HEAD:false" || "$state" == "$M2_HEAD:true" ) ]] &&
       cmp -- "$EXECUTOR_PATH" "$SOURCE/deploy/customer-git-rollout.sh"; then
    PREVIOUS_DIAGNOSIS_SHA="$BRIDGE_SHA"
    RETAINED_SCHEMA=m2
  elif [[ -z "$RETAIN_FROM_SHA" && "$RELEASE_SHA" == "$BRIDGE_SHA" &&
          "$EXPECTED_DB_HEAD" == "$M1_HEAD" && "$OLD_IMAGE_DB_HEAD" == "$M1_HEAD" &&
          "$state" == "$M1_HEAD:false" ]]; then
    PREVIOUS_DIAGNOSIS_SHA="$M1_SHA"
    RETAINED_SCHEMA=m1
  else
    echo "PRECHECK_FAILED: unsupported diagnosis source, target or preview database" >&2
    return 1
  fi
  for service in "${CONFIGURED_SERVICES[@]}"; do
    case "$service" in
      api-*|worker-*)
        printf '%s\n' "${SERVICES[@]}" | grep -Fxq "$service" || return 1
        ;;
    esac
  done
  printf '%s\n' "${CONFIGURED_SERVICES[@]}" | grep -Fxq migrate || return 1
  PREVIOUS_DIAGNOSIS_TREE=$(git -C "$SCRIPT_DIR" rev-parse "$PREVIOUS_DIAGNOSIS_SHA^{tree}") || return 1
  BEFORE_COMPOSE=$(freeze_diagnosis_compose) || return 1
  DIAGNOSIS_DSN_HASH=$(python3 -c '
import hashlib, json, sys
url = json.load(sys.stdin)["services"]["migrate"]["environment"]["VIDEO_REPLICA_DATABASE_URL"]
print(hashlib.sha256(url.replace("$$", "$").encode()).hexdigest())
' <<< "$BEFORE_COMPOSE") || return 1
  verify_diagnosis_roles "$PREVIOUS_DIAGNOSIS_SHA" "$PREVIOUS_DIAGNOSIS_TREE" || return 1
  # 此处仍未写入覆盖文件、归档或切换应用。提前核创建环境和恢复环境。
  stage_diagnosis_config "$source_schema" "" &&
    probe_diagnosis_plan &&
    stage_diagnosis_config "$RETAINED_SCHEMA" "$BUILD_BASE_IMAGE_ID" &&
    probe_diagnosis_plan || return 1
  FROZEN_COMPOSE=""
  DIAGNOSIS_STATE_BEFORE="$state"
  "$BUSINESS_CHECK" before "$PREVIOUS_DIAGNOSIS_SHA" "${state%%:*}"
}

stage_diagnosis_config() {
  local schema="$1" image="$2" service
  local images=()
  for service in "${SERVICES[@]}" migrate; do
    if [[ -n "$image" ]]; then
      images+=("$service=$image")
    elif [[ "$service" == migrate ]]; then
      images+=("migrate=${ROLLBACK_IMAGE_IDS[api-1]}")
    else
      images+=("$service=${ROLLBACK_IMAGE_IDS[$service]}")
    fi
  done
  FROZEN_COMPOSE=$(python3 -c '
import json, sys

identity, schema, probe = sys.argv[1:4]
command = ["sh", "-lc", "cd /opt/video-replica/server && exec python -c \"$$@\"", "sh", probe, identity, schema]
config = json.load(sys.stdin)
for argument in sys.argv[4:]:
    name, image = argument.split("=", 1)
    service = config["services"][name]
    patch = {"image": image, "pull_policy": "never",
             "environment": {"VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED": "0"}}
    if name == "migrate":
        patch["command"] = command
    env = {**service.get("environment", {}), **patch["environment"]}
    service.update(patch)
    service["environment"] = env
json.dump(config, sys.stdout)
' "${DIAGNOSIS_DB_ID%:*}" "$schema" "$DIAGNOSIS_PROBE" "${images[@]}" <<< "$BEFORE_COMPOSE"
  ) || return 1
  compose config --quiet >/dev/null 2>&1 || {
    echo "PRECHECK_FAILED: invalid frozen diagnosis Compose plan" >&2
    return 1
  }
}

probe_diagnosis_plan() {
  local service
  for service in "${SERVICES[@]}" migrate; do
    probe_diagnosis_role "$service" "" || {
      echo "PRECHECK_FAILED: diagnosis database identity mismatch for planned role: $service" >&2
      return 1
    }
  done
}

persist_diagnosis_override() {
  python3 -c '
import json, sys
from pathlib import Path

services = json.load(sys.stdin)["services"]
patch = {}
for name in sys.argv[2:]:
    service = services[name]
    patch[name] = {"image": service["image"], "pull_policy": "never",
                   "environment": {"VIDEO_REPLICA_ACCOUNT_DIAGNOSIS_V2_ENABLED": "0"}}
patch["migrate"]["command"] = services["migrate"]["command"]
path = Path(sys.argv[1])
temporary = path.with_suffix(".tmp")
temporary.write_text(json.dumps({"services": patch}) + "\n")
temporary.replace(path)
' "$IMAGE_OVERRIDE" "${SERVICES[@]}" migrate <<< "$FROZEN_COMPOSE"
}

restore_diagnosis_roles() {
  local state schema service
  state=$(diagnosis_database_state) || return 1
  case "$state" in
    "$M2_HEAD:true") schema=m2 ;;
    "$M1_HEAD:false") schema=m1 ;;
    *) return 1 ;;
  esac
  stage_diagnosis_config "$schema" "" && probe_diagnosis_plan &&
    probe_diagnosis_role migrate "" "$schema" && persist_diagnosis_override || return 1
  compose up -d --no-deps --pull never "${SERVICES[@]}" || return 1
  for service in "${SERVICES[@]}"; do
    wait_ready "$service" || return 1
  done
  verify_diagnosis_roles "$PREVIOUS_DIAGNOSIS_SHA" "$PREVIOUS_DIAGNOSIS_TREE" || return 1
  [[ "$(diagnosis_database_state)" == "$state" ]] || return 1
  RECOVERY_DB_HEAD="${state%%:*}"
  "$BUSINESS_CHECK" recovered "$PREVIOUS_DIAGNOSIS_SHA" "$RECOVERY_DB_HEAD"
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
  BUILD_BASE_IMAGE_REFERENCE="${VIDEO_REPLICA_BUILD_BASE_IMAGE:-$OLD_IMAGE}"
  BUILD_BASE_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$BUILD_BASE_IMAGE_REFERENCE") || return 1
  [[ "$BUILD_BASE_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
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
      state=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")
      if [[ "$state" == "healthy" || "$state" == "running" ]]; then
        return 0
      fi
    fi
    sleep 2
  done
  return 1
}

rollback() {
  local code="$1"
  local failed_line="$2"
  local failed_command="$3"
  trap - ERR
  local recovery_failed=0 cid restored_image
  printf 'DEPLOY_FAILED exit=%s line=%s command=%q\n' "$code" "$failed_line" "$failed_command"
  mark ROLLING_BACK
  # Stop only newly introduced optional roles; restore those previously running.
  if [[ "$ROLLOUT_STARTED" == "1" ]]; then
    for service in "${OPTIONAL_SERVICES[@]}"; do
      if printf '%s\n' "${SERVICES[@]}" | grep -Fxq "$service" &&
         ! printf '%s\n' "${ROLLBACK_SERVICES[@]}" | grep -Fxq "$service"; then
        if ! compose stop "$service"; then
          recovery_failed=1
        fi
        if ! cid=$(compose ps -q "$service") || [[ -n "$cid" ]]; then
          recovery_failed=1
        fi
      fi
    done
  fi
  if [[ "$IMAGE_SWITCHED" == "1" && "${GUARDED_MUTATION:-0}" != "1" ]]; then
    if [[ -f "$BACKUP/image-before.json" ]]; then
      cp -a "$BACKUP/image-before.json" "$IMAGE_OVERRIDE" || recovery_failed=1
    else
      rm -f -- "$IMAGE_OVERRIDE" || recovery_failed=1
    fi
  fi
  if [[ "$SITE_SWITCHED" == "1" ]]; then
    if [[ -f "$BACKUP/site-before.tar.gz" ]]; then
      find "$SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + || recovery_failed=1
      tar -xzf "$BACKUP/site-before.tar.gz" -C "$SITE" || recovery_failed=1
    fi
    # CW-019: 首次引入管理站点时没有旧制品；仅恢复本轮实际备份的管理站点。
    if [[ -f "$BACKUP/admin-site-before.tar.gz" ]]; then
      find "$ADMIN_SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + || recovery_failed=1
      tar -xzf "$BACKUP/admin-site-before.tar.gz" -C "$ADMIN_SITE" || recovery_failed=1
    fi
  fi
  if [[ "${GUARDED_MUTATION:-0}" == "1" ]]; then
    restore_diagnosis_roles || recovery_failed=1
  elif [[ "$ROLLOUT_STARTED" == "1" ]]; then
    # 恢复原覆盖文件后，额外用只读快照固定每个角色的真实镜像 ID。
    ROLLBACK_PINNED=1
    if [[ ! -s "$BACKUP/rollback-images.json" ]] ||
       ! compose up -d --no-deps "${ROLLBACK_SERVICES[@]}"; then
      recovery_failed=1
    else
      for service in "${ROLLBACK_SERVICES[@]}"; do
        if ! wait_ready "$service" || ! cid=$(compose ps -q "$service") || [[ -z "$cid" ]] ||
           ! restored_image=$(docker inspect -f '{{.Image}}' "$cid") ||
           [[ "$restored_image" != "${ROLLBACK_IMAGE_IDS[$service]}" ]]; then
          recovery_failed=1
        fi
      done
    fi
  fi
  if [[ "$recovery_failed" != "0" ]]; then
    mark FAILED_ROLLBACK_INCOMPLETE
    exit "$code"
  fi
  mark FAILED_ROLLED_BACK
  printf 'ROLLBACK_IMAGES=%s\nDATABASE_BACKUP=%s\nDATABASE_HEAD_LEFT_FORWARD_COMPATIBLE=%s\n' \
    "$BACKUP/running-images-before.json" "$BACKUP/database-before.dump" \
    "${RECOVERY_DB_HEAD:-${IMAGE_DB_HEAD:-unknown}}"
  exit "$code"
}
trap 'rollback "$?" "$LINENO" "$BASH_COMMAND"' ERR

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

cd "$ROOT"
mark PREFLIGHT
for command in git docker curl python3 flock; do
  require_command "$command"
done
exec 9>"$ROOT/deploy.lock"
flock -n 9 || { echo "PRECHECK_FAILED: another rollout is running" >&2; exit 1; }
[[ -f "$COMPOSE" && -r "$COMPOSE_ENV" && -d "$SITE" && -r "$CUSTOMER_ENV" ]]
[[ ! -e "$BUILD_CTX" && ! -e "$STAGE_SITE" && ! -e "$STAGE_ADMIN_SITE" && ! -e "$BACKUP" ]]
[[ "$(df -Pk "$ROOT" | awk 'NR == 2 {print $4}')" -gt 4194304 ]]
compose config --quiet
mapfile -t CONFIGURED_SERVICES < <(compose config --services)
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
snapshot_running_images
curl -fsS --max-time 20 "$PUBLIC_ORIGIN/health?preflight=$STAMP" >/dev/null
id "$SERVICE_USER" >/dev/null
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
HEADS_OUTPUT=$(docker run --rm -v "$SOURCE/server:/source:ro" --entrypoint sh "$OLD_IMAGE" -lc \
  'cd /source && alembic heads')
HEAD_COUNT=$(printf '%s\n' "$HEADS_OUTPUT" | awk '/\(head\)/ {count++} END {print count + 0}')
EXPECTED_DB_HEAD=$(printf '%s\n' "$HEADS_OUTPUT" | awk '/\(head\)/ {print $1}' | tail -n 1)
[[ "$HEAD_COUNT" == "1" && -n "$EXPECTED_DB_HEAD" ]]
# 从同一源码树和运行镜像读取迁移图；无法读取时保持关闭。
HISTORY_OUTPUT=$(docker run --rm -v "$SOURCE/server:/source:ro" --entrypoint sh "$OLD_IMAGE" -lc \
  'cd /source && alembic history')
[[ -n "$HISTORY_OUTPUT" ]]
require_reviewed_diagnosis_heads "$HISTORY_OUTPUT"
CURRENT_HEAD_BEFORE=""
if [[ "$EXPECTED_DB_HEAD" != "$M2_HEAD" && "$OLD_IMAGE_DB_HEAD" != "$M2_HEAD" &&
      "$RELEASE_SHA" != "$BRIDGE_SHA" && -z "$RETAIN_FROM_SHA$EXECUTOR_SHA$BUSINESS_CHECK" ]]; then
  CURRENT_HEAD_BEFORE=$(compose exec -T db sh -lc \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "SELECT version_num FROM alembic_version"')
fi
require_guarded_diagnosis_route
if [[ "$CURRENT_HEAD_BEFORE" != "$OLD_IMAGE_DB_HEAD" && "$CURRENT_HEAD_BEFORE" != "$EXPECTED_DB_HEAD" ]]; then
  echo "PRECHECK_FAILED: database revision is neither the active image head nor the target release head" >&2
  exit 1
fi

docker image inspect "$NODE_BUILD_IMAGE" >/dev/null 2>&1 || docker pull "$NODE_BUILD_IMAGE"
docker run --rm --entrypoint node "$NODE_BUILD_IMAGE" -e \
  'process.exit(Number(process.versions.node.split(".")[0]) >= 24 ? 0 : 1)'
python3 "$SOURCE/scripts/customer_release_preflight.py" \
  --env-file "$CUSTOMER_ENV" \
  --service-user "$SERVICE_USER"
docker run --rm -v "$SOURCE:/workspace" -w /workspace \
  -e "VITE_API_BASE_URL=$PUBLIC_ORIGIN" \
  -e "VITE_CLOUD_ADMIN_ORIGIN=$PUBLIC_ORIGIN" "$NODE_BUILD_IMAGE" sh -lc \
  'npm ci --ignore-scripts && npm run build:all && npm run verify:customer-bundle'
[[ -s "$SOURCE/client/dist/index.html" && -d "$SOURCE/client/dist/assets" ]]
EXPECTED_ASSET=$(grep -oE 'assets/[^" ]+\.js' "$SOURCE/client/dist/index.html" | head -n 1)
[[ -n "$EXPECTED_ASSET" ]]
# CW-019: build:all also produces the separately served admin artifact.
[[ -s "$SOURCE/client/dist-admin/index.html" && -d "$SOURCE/client/dist-admin/assets" ]]
EXPECTED_ADMIN_ASSET=$(grep -oE 'assets/[^" ]+\.js' "$SOURCE/client/dist-admin/index.html" | head -n 1)
[[ -n "$EXPECTED_ADMIN_ASSET" ]]

if [[ "$GUARDED_DIAGNOSIS" == "1" ]]; then
  [[ "$(diagnosis_database_state)" == "$DIAGNOSIS_STATE_BEFORE" ]]
fi
mark BACKUP
mkdir -p "$BACKUP"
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
# introduces dist-admin; rollback() keys off this file's existence.
if [[ -d "$ADMIN_SITE" ]]; then
  tar -czf "$BACKUP/admin-site-before.tar.gz" -C "$ADMIN_SITE" .
fi
printf '%s\n' "$CURRENT_HEAD_BEFORE" > "$BACKUP/database-revision-before.txt"
if [[ "$GUARDED_DIAGNOSIS" == "1" ]]; then
  # 与业务版本探针共用固定的数据库容器和连接参数。
  diagnosis_db_admin pg_dump -Fc > "$BACKUP/database-before.dump"
  [[ "$(diagnosis_database_state)" == "$DIAGNOSIS_STATE_BEFORE" ]]
else
  compose exec -T db sh -lc \
    'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$BACKUP/database-before.dump"
fi
[[ -s "$BACKUP/database-before.dump" ]]
docker exec -i "$DB_CONTAINER" pg_restore --list < "$BACKUP/database-before.dump" >/dev/null
sha256sum "$BACKUP/site-before.tar.gz" "$BACKUP/database-before.dump" > "$BACKUP/BACKUP-SHA256SUMS"
sha256sum "$BACKUP/running-images-before.json" "$BACKUP/rollback-images.json" "$BACKUP/build-base-image.json" >> "$BACKUP/BACKUP-SHA256SUMS"
if [[ -s "$BACKUP/admin-site-before.tar.gz" ]]; then
  sha256sum "$BACKUP/admin-site-before.tar.gz" >> "$BACKUP/BACKUP-SHA256SUMS"
fi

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
HEADS_OUTPUT=$(docker run --rm --entrypoint sh "$NEW_IMAGE" -lc 'cd /opt/video-replica/server && alembic heads')
HEAD_COUNT=$(printf '%s\n' "$HEADS_OUTPUT" | awk '/\(head\)/ {count++} END {print count + 0}')
IMAGE_DB_HEAD=$(printf '%s\n' "$HEADS_OUTPUT" | awk '/\(head\)/ {print $1}' | tail -n 1)
[[ "$HEAD_COUNT" == "1" && "$IMAGE_DB_HEAD" == "$EXPECTED_DB_HEAD" ]]

# 构建期间发生其他发布时，不以过期快照覆盖或回滚新的线上版本。
verify_running_image_snapshot
sha256sum --check "$BACKUP/compose.sha256"
if [[ -f "$BACKUP/image-before.json" ]]; then
  cmp -- "$BACKUP/image-before.json" "$IMAGE_OVERRIDE"
else
  [[ ! -e "$IMAGE_OVERRIDE" ]]
fi
mark MIGRATE
MIGRATION_SERVICE=api-1
IMAGE_SERVICES=("${SERVICES[@]}")
if printf '%s\n' "${CONFIGURED_SERVICES[@]}" | grep -Fxq migrate; then
  IMAGE_SERVICES+=(migrate)
  MIGRATION_SERVICE=migrate
fi
if [[ "$GUARDED_DIAGNOSIS" == "1" ]]; then
  NEW_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$NEW_IMAGE")
  [[ "$NEW_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]
  [[ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$NEW_IMAGE_ID")" == "$RELEASE_SHA" ]]
  [[ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.source-tree"}}' "$NEW_IMAGE_ID")" == "$RELEASE_TREE" ]]
  verify_diagnosis_roles "$PREVIOUS_DIAGNOSIS_SHA" "$PREVIOUS_DIAGNOSIS_TREE"
  [[ "$(diagnosis_database_state)" == "$DIAGNOSIS_STATE_BEFORE" ]]
  [[ "$(freeze_diagnosis_compose)" == "$BEFORE_COMPOSE" ]]
  stage_diagnosis_config "$RETAINED_SCHEMA" "$NEW_IMAGE_ID"
  probe_diagnosis_plan
  # 先安装停靠覆盖，迁移若已提交而应用切换失败，恢复也只读该保留库。
  GUARDED_MUTATION=1
  persist_diagnosis_override
  if [[ "$EXPECTED_DB_HEAD" == "$M2_HEAD" && "$DIAGNOSIS_STATE_BEFORE" == "$M1_HEAD:false" ]]; then
    if ! compose run --rm --no-deps --pull never migrate sh -lc \
      'cd /opt/video-replica/server && PGOPTIONS="${PGOPTIONS:+$PGOPTIONS }-c lock_timeout=${VIDEO_REPLICA_MIGRATION_LOCK_TIMEOUT:-5s}" alembic -x diagnosis_m2=guarded-rollout-v3 -x "diagnosis_database_identity=$1" upgrade head' \
      sh "$DIAGNOSIS_DB_ID" >/dev/null 2>&1; then
      echo "MIGRATION_FAILED: guarded diagnosis migration failed" >&2
      false
    fi
  fi
  probe_diagnosis_role migrate "" "$RETAINED_SCHEMA" || {
    echo "MIGRATION_FAILED: diagnosis version or identity does not match in migrate role" >&2
    false
  }
  if [[ "$RETAINED_SCHEMA" == m2 ]]; then
    [[ "$(diagnosis_database_state)" == "$M2_HEAD:true" ]]
  else
    [[ "$(diagnosis_database_state)" == "$M1_HEAD:false" ]]
  fi
  probe_diagnosis_plan
else
  write_image_override "$IMAGE_OVERRIDE" "$NEW_IMAGE" "${IMAGE_SERVICES[@]}"
  IMAGE_SWITCHED=1
  compose config --quiet
  # DDL 等待的上限由容器环境提供，避免锁队列抵住正常钱包请求。
  compose run --rm --no-deps "$MIGRATION_SERVICE" \
    sh -lc 'cd /opt/video-replica/server && PGOPTIONS="${PGOPTIONS:+$PGOPTIONS }-c lock_timeout=${VIDEO_REPLICA_MIGRATION_LOCK_TIMEOUT:-5s}" alembic upgrade head'
fi

mark ROLL_API
ROLLOUT_STARTED=1
for service in api-1 api-2; do
  mark "ROLLING_$service"
  compose up -d --no-deps "$service"
  wait_ready "$service"
done

mark ROLL_WORKERS
for service in "${WORKER_SERVICES[@]}"; do
  mark "ROLLING_$service"
  compose up -d --no-deps "$service"
  wait_ready "$service"
done

if [[ "$GUARDED_DIAGNOSIS" == "1" ]]; then
  STATE_AFTER=$(diagnosis_database_state)
  if [[ "$RETAINED_SCHEMA" == m2 ]]; then
    [[ "$STATE_AFTER" == "$M2_HEAD:true" ]]
  else
    [[ "$STATE_AFTER" == "$M1_HEAD:false" ]]
  fi
  CURRENT_DB_HEAD="${STATE_AFTER%%:*}"
  verify_diagnosis_roles "$RELEASE_SHA" "$RELEASE_TREE" "$NEW_IMAGE_ID"
  "$BUSINESS_CHECK" switched "$RELEASE_SHA" "$CURRENT_DB_HEAD"
else
  CURRENT_DB_HEAD=$(compose exec -T api-1 \
    sh -lc 'cd /opt/video-replica/server && alembic current' \
    | awk '/\(head\)/ {print $1}' | tail -n 1)
  [[ "$CURRENT_DB_HEAD" == "$IMAGE_DB_HEAD" ]]
fi

mark SITE
mkdir -p "$STAGE_SITE" "$STAGE_ADMIN_SITE"
cp -a "$SOURCE/client/dist"/. "$STAGE_SITE"/
grep -q "$EXPECTED_ASSET" "$STAGE_SITE/index.html"
cp -a "$SOURCE/client/dist-admin"/. "$STAGE_ADMIN_SITE"/
grep -q "$EXPECTED_ADMIN_ASSET" "$STAGE_ADMIN_SITE/index.html"
SITE_SWITCHED=1
find "$SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$STAGE_SITE"/. "$SITE"/
# CW-019: replace the admin artifact immediately after the customer one, both from
# staging dirs built out of the same $RELEASE_SHA. Nginx serves /admin/ from
# $ADMIN_SITE, so leaving it on the previous SHA would mix two releases.
mkdir -p "$ADMIN_SITE"
find "$ADMIN_SITE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$STAGE_ADMIN_SITE"/. "$ADMIN_SITE"/

mark VERIFY
if [[ "$GUARDED_DIAGNOSIS" == "1" ]]; then
  verify_diagnosis_roles "$RELEASE_SHA" "$RELEASE_TREE" "$NEW_IMAGE_ID"
else
  for service in "${SERVICES[@]}"; do
    cid=$(compose ps -q "$service")
    [[ -n "$cid" ]]
    [[ "$(docker inspect -f '{{.Config.Image}}' "$cid")" == "$NEW_IMAGE" ]]
    [[ "$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$cid")" == "$RELEASE_SHA" ]]
  done
fi
grep -q "$EXPECTED_ASSET" "$SITE/index.html"
grep -q "$EXPECTED_ADMIN_ASSET" "$ADMIN_SITE/index.html"
# 容器 running 不等于应用已能服务：uvicorn 启动窗口内 nginx 一律回 502，单次
# curl 会把健康的新版本误判成失败并触发回滚（2026-10-04 62f6214 发版连续两次
# 因此回滚）。轮询至多 5 分钟，每次失败留一条 HEALTH_RETRY 日志便于定位。
for _health_attempt in $(seq 1 30); do
  curl -fsS --max-time 10 "$PUBLIC_ORIGIN/health?release=$SHORT_SHA" >/dev/null && break
  echo "HEALTH_RETRY_${_health_attempt}"
  sleep 10
done
curl -fsS --max-time 10 "$PUBLIC_ORIGIN/health?release=$SHORT_SHA" >/dev/null
CUSTOMER_HTML=$(curl -fsS --max-time 20 "$PUBLIC_ORIGIN/customer?release=$SHORT_SHA")
grep -q "$EXPECTED_ASSET" <<< "$CUSTOMER_HTML"
# CW-019: prove /admin is really served from the new admin artifact. Before this
# task the customer bundle itself rendered AdminApp at /admin; now it cannot, so a
# missing nginx `location ^~ /admin/` block or a missing dist-admin would otherwise
# degrade to the customer activation screen (or a 500 redirect cycle) while this
# script still reported SUCCESS.
ADMIN_HTML=$(curl -fsS --max-time 20 "$PUBLIC_ORIGIN/admin/?release=$SHORT_SHA")
grep -q "$EXPECTED_ADMIN_ASSET" <<< "$ADMIN_HTML"
compose exec -T api-1 sh -lc \
  "cd /opt/video-replica/server && python -c 'from app.main import app; assert \"/api/control/customer-sessions/live\" in app.openapi()[\"paths\"]'"

trap - ERR
mark SUCCESS
printf 'DEPLOYED=%s\nRELEASE_SHA=%s\nRELEASE_TREE=%s\nPREVIOUS_IMAGE=%s\nNEW_IMAGE=%s\nDATABASE_HEAD_BEFORE=%s\nDATABASE_HEAD_AFTER=%s\nCLIENT_ASSET=%s\nADMIN_SITE=%s\nADMIN_ASSET=%s\nDATABASE_BACKUP=%s\n' \
  "$STAMP" "$RELEASE_SHA" "$RELEASE_TREE" "$OLD_IMAGE" "$NEW_IMAGE" \
  "$CURRENT_HEAD_BEFORE" "$CURRENT_DB_HEAD" "$EXPECTED_ASSET" \
  "$ADMIN_SITE" "$EXPECTED_ADMIN_ASSET" "$BACKUP/database-before.dump"
