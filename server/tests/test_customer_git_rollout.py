from __future__ import annotations

import json
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_rollout_uses_installed_topology_before_fetching_new_release() -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    assert 'COMPOSE="${CUSTOMER_COMPOSE:-$SCRIPT_DIR/customer/compose.yaml}"' in script
    assert 'COMPOSE_ENV="${CUSTOMER_COMPOSE_ENV:-/etc/video-replica/compose.env}"' in script
    assert "text.replace(old, new)" not in script


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only：断言 0600 权限位，Windows 的 st_mode 结构性不满足",
)
def test_image_override_changes_parameterized_images_without_touching_topology(
    tmp_path: Path,
) -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    start = script.index("write_image_override() {")
    function = script[start : script.index("\n}\n", start) + 3]
    target = tmp_path / "image.json"
    subprocess.run(
        [
            "bash",
            "-c",
            function + '\nwrite_image_override "$1" "$2" api-1 worker-1 migrate',
            "test",
            str(target),
            "registry.example/release:abc",
        ],
        check=True,
    )
    document = json.loads(target.read_text())
    assert document == {
        "services": {
            service: {"image": "registry.example/release:abc"}
            for service in ("api-1", "worker-1", "migrate")
        }
    }
    assert target.stat().st_mode & 0o077 == 0


def test_bootstrap_records_the_database_head_required_by_first_upgrade() -> None:
    script = (REPO_ROOT / "deploy/customer/bootstrap-base-image.sh").read_text(encoding="utf-8")
    assert "video-replica.database-head=$EXPECTED_DB_HEAD" in script
    assert "org.opencontainers.image.revision=$RELEASE_SHA" in script


def test_target_schema_is_read_with_the_verified_build_dependencies() -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    start = script.index('HEADS_OUTPUT=$(docker run --rm -v "$SOURCE/server:/source:ro"')
    query = script[start : script.index("EXPECTED_DB_HEAD=", start)]
    assert '--entrypoint sh "$BUILD_BASE_IMAGE_ID"' in query
    assert "cd /source && alembic heads" in query


def _rollout_function(name: str) -> str:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    start = script.index(f"{name}() {{")
    return script[start : script.index("\n}\n", start) + 3]


@pytest.fixture
def static_release(tmp_path: Path) -> Path:
    # 模拟 Git 在 umask 077 下检出 public，构建器另外生成可读的 JS。
    for dist, prefix in [("dist", "/"), ("dist-admin", "/admin/")]:
        root = tmp_path / "client" / dist
        (root / "assets").mkdir(parents=True)
        (root / "index.html").write_text(f'<script src="{prefix}assets/app.js"></script>')
        (root / "assets/app.js").write_text(dist)
        for ext in ("ico", "svg", "png"):
            icon = root / f"favicon.{ext}"
            icon.write_bytes(b"\x00" + icon.name.encode() + dist.encode())
            icon.chmod(0o600)
    platforms = tmp_path / "client/dist/platforms"
    platforms.mkdir(mode=0o700)
    for name in (
        "douyin.ico",
        "kuaishou.ico",
        "wechat_channels.ico",
        "xiaohongshu.ico",
        "sources.json",
    ):
        (platforms / name).write_text(name)
        (platforms / name).chmod(0o600)
    (tmp_path / "site").mkdir(mode=0o700)
    (tmp_path / "site/old").touch()
    (tmp_path / "backup").mkdir(mode=0o700)
    (tmp_path / "backup/settings").touch(mode=0o600)
    return tmp_path


def _run_static_release(
    root: Path, before_site: str = "", origin: str = "", during_build: str = ""
) -> subprocess.CompletedProcess[str]:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    definitions = "".join(
        _rollout_function(name)
        for name in ("static_manifest", "entry_asset", "check_static_sites", "verify_public_static")
    )
    build_end = script.index("\n", script.index("npm run verify:customer-bundle'"))
    preflight = script[build_end : script.index("API_CONTAINER=$(compose ps -q api-1)")]
    stop = script.index("mark STOP_WRITERS")
    last_check = script[script.rindex("\nverify_environment\n", 0, stop) : stop]
    cutover = script[script.index("mark SITE") : script.index("mark VERIFY")]
    public = ""
    if origin:
        start = script.index("\n", script.rindex('curl -fsS --max-time 10 "$PUBLIC_ORIGIN/health?'))
        public = script[start : script.index("compose exec -T api-1 sh", start)]
    setup = """
set -Eeuo pipefail
SHORT_SHA=abc1234
PUBLIC_ORIGIN=$1
SOURCE=$PWD
STAGE_SITE=$PWD/stage
STAGE_ADMIN_SITE=$PWD/stage-admin
SITE=$PWD/site
ADMIN_SITE=$PWD/admin
mark() { echo "$1"; }
verify_environment() { :; }
"""
    return subprocess.run(
        [
            "bash",
            "-c",
            "\n".join(
                [
                    definitions,
                    setup,
                    script[script.index("umask ") : script.index("compose() {")],
                    preflight,
                    "touch backup/new",
                    during_build,
                    last_check,
                    "mark STOP_WRITERS",
                    before_site,
                    cutover,
                    public,
                ]
            ),
            "test",
            origin,
        ],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=10,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
def test_static_release_repairs_only_public_copies(static_release: Path) -> None:
    result = _run_static_release(static_release)
    assert result.returncode == 0, result.stderr
    for name, stage, dist in [("site", "stage", "dist"), ("admin", "stage-admin", "dist-admin")]:
        source = static_release / "client" / dist
        for target in [static_release / name, static_release / stage]:
            for path in [target, *target.rglob("*")]:
                assert path.stat().st_mode & 0o7777 == (0o755 if path.is_dir() else 0o644), path
            for path in source.rglob("*"):
                if path.is_file():
                    assert (target / path.relative_to(source)).read_bytes() == path.read_bytes()
        assert (source / "favicon.ico").stat().st_mode & 0o777 == 0o600
    for name, mode in [
        ("client/dist/platforms", 0o700),
        ("backup", 0o700),
        ("backup/settings", 0o600),
        ("backup/new", 0o600),
    ]:
        assert (static_release / name).stat().st_mode & 0o777 == mode


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
def test_static_changes_during_build_are_caught_before_stopping_writers(
    static_release: Path,
) -> None:
    result = _run_static_release(static_release, during_build="chmod 0600 stage-admin/favicon.ico")
    assert result.returncode != 0
    assert "stage-admin/favicon.ico" in result.stderr
    assert "STOP_WRITERS" not in result.stdout
    assert (static_release / "site/old").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
@pytest.mark.parametrize(
    "fault", ["link", "hardlink", "missing-js", "fifo", "hidden", "site-link", "stage-link"]
)
def test_static_preflight_aborts_before_backup_and_site(static_release: Path, fault: str) -> None:
    admin = static_release / "client/dist-admin"
    if fault == "link":
        (admin / "assets/external").symlink_to(static_release / "backup")
    elif fault == "hardlink":
        (admin / "external").hardlink_to(static_release / "backup/settings")
    elif fault == "missing-js":
        (admin / "assets/app.js").unlink()
    elif fault == "fifo":
        subprocess.run(["mkfifo", admin / "pipe"], check=True, timeout=5)
    elif fault in {"site-link", "stage-link"}:
        name = "admin" if fault == "site-link" else "stage-admin"
        (static_release / name).symlink_to(static_release / "backup")
    else:
        (admin / ".env").touch()
    result = _run_static_release(static_release)
    assert result.returncode != 0
    assert "SITE" not in result.stdout
    assert not (static_release / "backup/new").exists()
    assert (static_release / "site/old").exists()
    assert (static_release / "backup/settings").stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
@pytest.mark.parametrize(
    "drift", ["chmod 0700 stage/platforms", "echo stale > stage-admin/favicon.ico"]
)
def test_static_stage_drift_blocks_both_replacements(static_release: Path, drift: str) -> None:
    result = _run_static_release(static_release, drift)
    assert "SITE" in result.stdout
    assert result.returncode != 0
    assert (static_release / "site/old").exists()
    assert not (static_release / "admin").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
def test_static_cutover_rechecks_installed_permissions(static_release: Path) -> None:
    result = _run_static_release(
        static_release,
        'cp() { command cp "$@"; chmod 0600 "$SITE/favicon.svg"; }',
    )
    assert result.returncode != 0
    assert "静态资源权限异常" in result.stderr
    assert "site/favicon.svg" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 权限位和 Bash")
@pytest.mark.parametrize("fault", ["", "/admin/favicon.ico", "/platforms/douyin.ico", "/admin/"])
def test_static_public_checks_detect_forbidden_and_spa_fallback(
    static_release: Path, fault: str
) -> None:
    expected = {}
    for name, prefix, index in [("dist", "/", "/customer"), ("dist-admin", "/admin/", "/admin/")]:
        root = static_release / "client" / name
        for file in root.rglob("*"):
            if file.is_file():
                url = (
                    index
                    if file.name == "index.html"
                    else prefix + file.relative_to(root).as_posix()
                )
                expected[url] = file.read_bytes()
    visited = set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = self.path.removesuffix("?release=abc1234")
            visited.add(url)
            if url == fault == "/admin/favicon.ico":
                self.send_error(403)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(expected["/customer"] if url == fault else expected[url])

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            result = _run_static_release(
                static_release, origin=f"http://127.0.0.1:{server.server_port}"
            )
        finally:
            server.shutdown()
            thread.join()
    if fault:
        assert result.returncode != 0
        assert fault in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert visited == expected.keys()


_API_IMAGE = "sha256:" + "a" * 64
_WORKER_IMAGE = "sha256:" + "b" * 64
_NEW_IMAGE = "sha256:" + "c" * 64
_DRIFTED_IMAGE = "sha256:" + "d" * 64
_REQUIRED = ["api-1", "api-2", "worker-1", "worker-2", "worker-3", "worker-4"]
_OPTIONAL = ["worker-viral", "worker-publish"]


@pytest.mark.parametrize(
    "failure",
    [
        "",
        "stop",
        "restarted",
        "extra-client",
        "prepared",
        "compose-env",
        "customer-env",
        "env-path",
        "shell-env",
        "worker-dsn",
        "wrong-target",
        "target-multi-head",
        "post-env",
        "bad-override",
        "drift",
        "migration",
        "unknown-head",
        "multi-head",
        "mixed-revision",
        "wrong-head",
        "pre-denied",
        "post-denied",
        "new-write",
        "stop-after-write",
    ],
)
def test_cutover_stops_old_processes_and_never_restarts_them_after_migration(
    tmp_path: Path, failure: str
) -> None:
    bash = shutil.which("bash")
    if sys.platform == "win32":
        bash = r"C:\Program Files\Git\bin\bash.exe"
    assert bash
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    functions = script[script.index("single_head() {") : script.index("require_command() {")]
    cutover = script[script.index("mark STOP_WRITERS") : script.index("mark SITE")]
    harness = r"""
set -Eeuo pipefail
cd "$1"
failure="$2"
PYTHON_EXE="$3"
CUTOVER_STARTED=0
RELEASE_SHA=1234567890123456789012345678901234567890
BACKUP=backup
mkdir "$BACKUP"
COMPOSE=compose.yaml
COMPOSE_ENV=compose.env
CUSTOMER_ENV="$PWD/customer.env"
EFFECTIVE_PATH="$CUSTOMER_ENV"
echo source > "$COMPOSE_ENV"
echo original > "$CUSTOMER_ENV"
echo topology > "$COMPOSE"
sha256sum "$COMPOSE" > "$BACKUP/compose.sha256"
IMAGE_OVERRIDE=image.json
NEW_IMAGE_ID=new
IMAGE_DB_HEAD=schema2
CURRENT_HEAD_BEFORE=schema1
DB_CONTAINER=db
MIGRATION_SERVICE=migrate
SERVICES=(api-1 api-2 worker-1 worker-2 worker-3 worker-4 worker-viral worker-publish)
WORKER_SERVICES=("${SERVICES[@]:2}")
IMAGE_SERVICES=("${SERVICES[@]}" migrate)
DB_IDENTITY='business|123|456.000000'
EFFECTIVE_ENV=source
for file in site-before.tar.gz running-images-before.json \
            rollback-images.json build-base-image.json; do
    echo backup > "backup/$file"
done
echo schema1 > revision
echo running > processes
mark() { echo "$1" > status; echo "$1" >> events; }
timeout() { shift 3; "$@"; }
python3() { "$PYTHON_EXE" "$@"; }
wait_ready() { [[ "$failure" != *write ]]; }
write_image_override() {
    [[ "$failure" != bad-override ]] || return 1
    echo "$2" > "$1"
}
compose() {
    echo "$*" >> events
    case "$*" in
        stop*)
            if [[ "$failure" == stop || ( "$failure" == stop-after-write && -e wrote ) ]]; then
                return 1
            fi
            echo exited > processes ;;
        'ps --all -q') printf '%s\n' db "${IMAGE_SERVICES[@]}" ;;
        'ps -q db') echo db ;;
        *pg_stat_activity*)
            if [[ "$failure" == extra-client ]]; then printf '1\n0\n'
            elif [[ "$failure" == prepared ]]; then printf '0\n1\n'
            else printf '0\n0\n'; fi ;;
        exec*pg_postmaster_start_time*) echo "$DB_IDENTITY" ;;
        exec*version_num*) cat revision ;;
        *pg_dump*) echo dump ;;
        *upgrade*)
            # 保留真实的 sh -lc 与 Python 校验，只替换容器目录和外部程序。
            shift 7
            cd() { :; }
            sh() { local command="$2"; shift 3; eval "$command"; }
            python() { "$PYTHON_EXE" "$@"; }
            alembic() { [[ "$*" == 'upgrade head' ]]; }
            "$@" || return 1
            echo applied > ddl
            echo schema2 > revision
            case "$failure" in
                migration) return 124 ;;
                unknown-head) : > revision ;;
                wrong-head) echo schema1 > revision ;;
                multi-head) printf 'schema1\nschema2\n' > revision ;;
            esac ;;
        *current*)
            if [[ "$failure" == mixed-revision ]]; then echo schema1; fi
            echo 'schema2 (head) (mergepoint)' ;;
        up*)
            [[ $(cat "$IMAGE_OVERRIDE") == new && $(cat revision) == schema2 ]]
            echo running > processes
            echo wrote > wrote ;;
        'config --quiet') ;;
        'config --format json'|'config --format json --no-env-resolution')
            printf '{"name":"release","services":{"db":{"environment":{}}'
            for service in "${IMAGE_SERVICES[@]}"; do
                target="$EFFECTIVE_ENV"
                if [[ "$failure" == worker-dsn && "$service" == worker-2 ]]; then
                    target=other
                fi
                printf ',"%s":{"env_file":[{"path":"%s"}],' "$service" "$EFFECTIVE_PATH"
                printf '"environment":{"VIDEO_REPLICA_DATABASE_URL":"%s"}}' "$target"
            done
            echo '}}' ;;
        *) return 1 ;;
    esac
}
docker() {
    if [[ "$1" == inspect ]]; then
        if [[ "$failure" == restarted && "${!#}" == worker-viral ]]; then
            echo 'running unless-stopped'
        else
            echo "$(cat processes) unless-stopped"
        fi
    else
        [[ "$1" == exec ]]
    fi
}
"""
    confirm = r"""
ENVIRONMENT_BEFORE=$(environment_state)
: > events
confirm_phase() {
    echo "confirm $1" >> events
    case "$failure:$1" in
        compose-env:PRE) echo other > "$COMPOSE_ENV" ;;
        customer-env:PRE|post-env:POST) echo other > "$CUSTOMER_ENV" ;;
        env-path:PRE) EFFECTIVE_PATH="$PWD/another.env" ;;
        shell-env:PRE) EFFECTIVE_ENV=other ;;
    esac
    if [[ "$failure" == drift && "$1" == POST ]]; then
        echo old > "$IMAGE_OVERRIDE"
    fi
    [[ "$failure" != "${1,,}-denied" ]]
}
"""
    check = tmp_path / "cutover.sh"
    check.write_text(harness + functions + confirm + cutover, encoding="utf-8", newline="\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").touch()
    (tmp_path / "app" / "db_pg.py").write_text(
        "from types import SimpleNamespace\n"
        "def resolve_database_config(): return SimpleNamespace(dsn='effective')\n"
        "def validate_customer_production(config): assert config.dsn == 'effective'\n"
    )
    heads = [("schema1",), ("schema2",)] if failure == "target-multi-head" else [("schema1",)]
    (tmp_path / "psycopg.py").write_text(
        f"""class Connection:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, sql):
        self.sql = sql
        return self
    def fetchone(self):
        assert 'pg_postmaster_start_time()' in self.sql
        return ({"other" if failure == "wrong-target" else "business"!r}, 123, '456.000000')
    def fetchall(self):
        assert self.sql == 'SELECT version_num FROM alembic_version'
        return {heads!r}
def connect(dsn, connect_timeout):
    assert dsn == 'effective' and connect_timeout == 10
    return Connection()
"""
    )
    result = subprocess.run(
        [bash, check.as_posix(), tmp_path.as_posix(), failure, Path(sys.executable).as_posix()],
        capture_output=True,
        timeout=30,
    )
    if failure == "worker-dsn":
        assert result.returncode != 0
        assert b"application database targets differ" in result.stderr
        assert not (tmp_path / "status").exists()
        return
    assert (tmp_path / "events").exists(), result.stderr
    events = (tmp_path / "events").read_text().splitlines()
    starts = [event for event in events if event.startswith("up ")]
    upgrades = [event for event in events if "alembic upgrade" in event]
    if failure in {
        "stop",
        "restarted",
        "extra-client",
        "prepared",
        "bad-override",
        "pre-denied",
        "compose-env",
        "customer-env",
        "shell-env",
        "env-path",
    }:
        assert not upgrades
    elif failure in {"wrong-target", "target-multi-head"}:
        assert len(upgrades) == 1
        assert b"migration target identity or revision mismatch" in result.stderr
        assert not (tmp_path / "ddl").exists()
    else:
        assert len(upgrades) == 1, (events, result.stderr)
        upgrade = events.index(upgrades[0])
        assert all(service in events[1] for service in _REQUIRED + _OPTIONAL + ["migrate"])
        assert events[1].startswith("stop ")
        assert events.index("confirm PRE") < upgrade
        assert (tmp_path / "backup/database-before.dump").read_text().strip() == "dump"
    if failure:
        assert result.returncode != 0
        if failure.endswith("write"):
            assert len(starts) == 1
            assert (tmp_path / "image.json").read_text().strip() == "new"
            assert (tmp_path / "wrote").exists()
        else:
            assert not starts
        if failure == "post-env":
            assert (tmp_path / "ddl").exists()
        status = (tmp_path / "status").read_text().strip()
        if failure in {"stop", "restarted", "stop-after-write"}:
            assert status == "FAILED_STOP_UNCONFIRMED"
        else:
            assert status == "FAILED_MAINTENANCE"
            assert (tmp_path / "processes").read_text().strip() == "exited"
    else:
        assert result.returncode == 0, (events, result.stderr)
        assert [event.split()[-1] for event in starts] == _REQUIRED + _OPTIONAL
        assert upgrade < events.index("confirm POST") < events.index(starts[0])


# 真实执行发布函数，Docker 边界用本地进程模拟；不连接守护进程或生产服务。
_MOCK_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["ROLLOUT_TEST_ROOT"])
path = root / "docker-state.json"
state = json.loads(path.read_text())
args = sys.argv[1:]
with (root / "docker-commands.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\n")
result = ""
exit_code = 0
if args[0] == "inspect":
    container = state["containers"][args[-1]]
    result = {
        "{{.Image}}": container["image"],
        "{{.Config.Image}}": container["reference"],
        "{{.State.Running}}": str(container["running"]).lower(),
    }[args[2]]
elif args[:2] == ["image", "inspect"]:
    image = state["aliases"].get(args[-1], args[-1])
    if not image:
        sys.exit("No such image")
    if args[3] == "{{.Id}}":
        result = image
    elif args[3] == "{{.Config.User}}":
        result = "root"
    else:
        result = state["heads"][image]
elif args[:2] == ["image", "tag"]:
    state["aliases"][args[-1]] = args[-2]
elif args[0] == "run":
    image = args[4]
    manifest = Path(args[-1]).name
    result = (root / "server" / manifest).read_text()
    if image == state["incompatible_image"] and manifest == state["incompatible_dependency"]:
        result = result.replace("1.0", "2.0")
elif args[0] == "build":
    dockerfile = (Path(args[-1]) / "Dockerfile").read_text()
    reference = dockerfile.splitlines()[0].removeprefix("FROM ")
    if reference.startswith("sha256:"):
        raise AssertionError("BuildKit FROM cannot resolve a local image ID")
    state["built_from_id"] = state["aliases"][reference]
    state["dockerfile"] = dockerfile
    state["build_command"] = args
elif args[0] == "compose":
    files = []
    i = 1
    while args[i].startswith("-"):
        if args[i] == "-f":
            files.append(args[i + 1])
        i += 2
    command = args[i:]
    if command[:2] == ["ps", "-q"]:
        service = command[-1]
        if state["containers"][service]["running"]:
            result = service
    else:
        raise AssertionError(command)
else:
    raise AssertionError(args)
path.write_text(json.dumps(state))
if result:
    print(result)
sys.exit(exit_code)
"""


def _run_rollout_mock(
    tmp_path: Path,
    *,
    mode: str = "select",
    previous: bool = False,
    incompatible: str | bool = False,
    base_override: str = "",
    incompatible_image: str = "",
    incompatible_dependency: str = "",
    inspected_id: str = _NEW_IMAGE,
) -> tuple[subprocess.CompletedProcess[bytes], str]:
    import os

    services = _REQUIRED + _OPTIONAL
    baseline = {
        service: {
            "reference": "api:stable" if service.startswith("api-") else "worker:old",
            "image": _API_IMAGE if service.startswith("api-") else _WORKER_IMAGE,
            "running": service != "worker-publish",
        }
        for service in services
    }
    if mode == "missing-required":
        baseline["worker-1"]["running"] = False
    aliases = {"api:stable": _API_IMAGE, "worker:old": _WORKER_IMAGE, "new": _NEW_IMAGE}
    if inspected_id != _NEW_IMAGE:
        aliases[_NEW_IMAGE] = inspected_id
    state = {
        "containers": baseline,
        "heads": {
            _API_IMAGE: "schema1",
            _WORKER_IMAGE: ""
            if incompatible == "missing"
            else "schema2"
            if incompatible
            else "schema1",
        },
        "aliases": aliases,
        "drifted_image": _DRIFTED_IMAGE,
        "incompatible_image": incompatible_image,
        "incompatible_dependency": incompatible_dependency,
    }
    (tmp_path / "docker-state.json").write_text(json.dumps(state))
    topology = json.dumps({"services": {k: {"image": v["reference"]} for k, v in baseline.items()}})
    (tmp_path / "compose.json").write_text(topology)
    previous_text = '{"services":{"api-1":{"image":"api:stable"}},"x-keep":{"value":42}}'
    if previous:
        (tmp_path / "image.json").write_text(previous_text)
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin/docker"
    docker.write_text(_MOCK_DOCKER)
    docker.chmod(0o700)
    harness = r"""
set -Eeuo pipefail
ROOT="$1"
export ROLLOUT_TEST_ROOT="$ROOT"
export PATH="$ROOT/bin:$PATH"
BACKUP="$ROOT/backup"
IMAGE_OVERRIDE="$ROOT/image.json"
COMPOSE="$ROOT/compose.json"
COMPOSE_ENV="$ROOT/compose.env"
SITE="$ROOT/site"
ADMIN_SITE="$ROOT/admin"
SHORT_SHA=1234567
STAMP=test-release
declare -A ROLLBACK_IMAGE_IDS=()
REQUIRED_SERVICES=(api-1 api-2 worker-1 worker-2 worker-3 worker-4)
OPTIONAL_SERVICES=(worker-viral worker-publish)
SERVICES=("${REQUIRED_SERVICES[@]}" worker-viral worker-publish)
mark() { echo "$1" > "$ROOT/status"; }
"""
    functions = "\n".join(
        _rollout_function(name)
        for name in (
            "compose",
            "snapshot_running_images",
            "verify_running_image_snapshot",
            "write_rollback_images",
            "write_image_override",
            "resolve_build_base_image",
            "dependency_manifest_hash",
            "pin_build_base_image",
        )
    )
    invocation = "snapshot_running_images\n"
    if mode == "build":
        (tmp_path / "server").mkdir()
        (tmp_path / "server/pyproject.toml").write_text(
            '[project]\nrequires-python = ">=3.12"\ndependencies = ["demo==1.0"]\n'
        )
        (tmp_path / "server/uv.lock").write_text('[[package]]\nname = "demo"\nversion = "1.0"\n')
        script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
        start = script.index("\nresolve_build_base_image\n")
        end = script.index("\nHEADS_OUTPUT=", start)
        invocation += 'SOURCE="$ROOT"\n' + script[start:end] + "\n"
    invocation += r"""
mkdir "$BACKUP"
write_rollback_images
if [[ -f "$IMAGE_OVERRIDE" ]]; then cp -a "$IMAGE_OVERRIDE" "$BACKUP/image-before.json"; fi
"""
    if mode == "drift":
        invocation += r"""
python3 - "$ROOT/docker-state.json" <<'PY'
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
state = json.loads(path.read_text())
state["containers"]["api-1"]["image"] = state["aliases"]["new"]
path.write_text(json.dumps(state))
PY
"""
    invocation += r"""
verify_running_image_snapshot
write_image_override "$IMAGE_OVERRIDE" new "${SERVICES[@]}"
"""
    if mode == "build":
        invocation += r"""
BUILD_CTX="$ROOT/build"
mkdir "$BUILD_CTX"
RELEASE_SHA=1234567890123456789012345678901234567890
RELEASE_TREE=abcdefabcdefabcdefabcdefabcdefabcdefabcd
EXPECTED_DB_HEAD=schema1
NEW_IMAGE=new
python3 - "$ROOT/docker-state.json" <<'PY'
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
state = json.loads(path.read_text())
for reference in ("api:stable", "worker:old"):
    state["aliases"][reference] = state["drifted_image"]
path.write_text(json.dumps(state))
PY
pin_build_base_image
"""
        start = script.index("{\n  printf 'FROM ")
        end = script.index("NEW_IMAGE_ID=$(docker image inspect")
        invocation += script[start:end]
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    environment.pop("VIDEO_REPLICA_BUILD_BASE_IMAGE", None)
    if base_override:
        environment["VIDEO_REPLICA_BUILD_BASE_IMAGE"] = base_override
    result = subprocess.run(
        ["bash", "-c", harness + functions + invocation, "test", str(tmp_path)],
        capture_output=True,
        env=environment,
    )
    assert (tmp_path / "compose.json").read_text() == topology
    return result, previous_text


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
def test_rollout_accepts_mixed_images_and_pins_actual_running_ids(tmp_path: Path) -> None:
    result, _ = _run_rollout_mock(tmp_path, mode="select")
    assert result.returncode == 0, result.stderr.decode()
    inventory = json.loads((tmp_path / "backup/running-images-before.json").read_text())
    assert set(inventory) == set(_REQUIRED + ["worker-viral"])
    assert inventory["api-1"]["image_id"] == _API_IMAGE
    assert inventory["worker-1"]["image_id"] == _WORKER_IMAGE
    selected = json.loads((tmp_path / "image.json").read_text())
    assert selected == {"services": {s: {"image": "new"} for s in _REQUIRED + _OPTIONAL}}
    commands = [
        json.loads(line) for line in (tmp_path / "docker-commands.jsonl").read_text().splitlines()
    ]
    first_tag = next(i for i, c in enumerate(commands) if c[:2] == ["image", "tag"])
    assert all(
        c[0] == "inspect" or c[:2] == ["image", "inspect"] or "ps" in c
        for c in commands[:first_tag]
    )
    assert len([c for c in commands if c[:2] == ["image", "tag"]]) == 7


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize("incompatible", ["different", "missing"])
def test_rollout_rejects_incompatible_running_schema_before_mutation(
    tmp_path: Path, incompatible: str
) -> None:
    result, _ = _run_rollout_mock(tmp_path, incompatible=incompatible)
    assert result.returncode != 0
    assert b"incompatible running image database head" in result.stderr
    assert not (tmp_path / "backup").exists()
    assert not (tmp_path / "image.json").exists()
    commands = [
        json.loads(line) for line in (tmp_path / "docker-commands.jsonl").read_text().splitlines()
    ]
    assert all(c[0] == "inspect" or c[:2] == ["image", "inspect"] or "ps" in c for c in commands)


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize("mode", ["missing-required", "drift"])
def test_rollout_refuses_missing_or_changed_baseline_without_switching_override(
    tmp_path: Path, mode: str
) -> None:
    result, previous = _run_rollout_mock(tmp_path, mode=mode, previous=True)
    assert result.returncode != 0
    assert (tmp_path / "image.json").read_text() == previous
    if mode == "missing-required":
        assert b"required service is not running" in result.stderr
    else:
        assert b"running image changed after snapshot" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize(
    "base_override,local_id,expected",
    [
        ("", "", _API_IMAGE),
        ("", _NEW_IMAGE + "\n", _NEW_IMAGE),
        ("", _NEW_IMAGE, _NEW_IMAGE),
        ("worker:old", _NEW_IMAGE, _WORKER_IMAGE),
        ("worker:old", "invalid", _WORKER_IMAGE),
    ],
)
def test_build_dockerfile_uses_named_anchor_pinned_before_source_tag_drift(
    tmp_path: Path, base_override: str, local_id: str, expected: str
) -> None:
    if local_id:
        (tmp_path / "build-base-image.id").write_text(local_id)
    result, _ = _run_rollout_mock(
        tmp_path,
        mode="build",
        base_override=base_override,
        incompatible_image=_API_IMAGE if local_id else "",
        incompatible_dependency="uv.lock",
    )
    assert result.returncode == 0, result.stderr.decode()
    state = json.loads((tmp_path / "docker-state.json").read_text())
    assert state["aliases"]["api:stable"] == state["aliases"]["worker:old"] == _DRIFTED_IMAGE
    assert state["built_from_id"] == expected
    assert (
        state["dockerfile"].splitlines()[0]
        == "FROM video-replica-rollback:1234567-test-release-build-base"
    )
    assert "COPY server/app /opt/video-replica/server/app" in state["dockerfile"]
    assert state["build_command"][-3:] == ["-t", "new", str(tmp_path / "build")]
    assert (
        "org.opencontainers.image.revision=1234567890123456789012345678901234567890"
        in state["build_command"]
    )
    evidence = json.loads((tmp_path / "backup/build-base-image.json").read_text())
    assert evidence["image_id"] == expected
    assert evidence["reference"] == (base_override or expected)


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize(
    "content,inspected_id",
    [
        ("", _NEW_IMAGE),
        ("worker:old", _NEW_IMAGE),
        (_NEW_IMAGE + "\n\n", _NEW_IMAGE),
        (_NEW_IMAGE + "\n" + _API_IMAGE, _NEW_IMAGE),
        (_NEW_IMAGE + "\x00", _NEW_IMAGE),
        (_NEW_IMAGE, _DRIFTED_IMAGE),
    ],
)
def test_build_rejects_invalid_local_base_image_before_backup(
    tmp_path: Path, content: str, inspected_id: str
) -> None:
    (tmp_path / "build-base-image.id").write_text(content)
    result, _ = _run_rollout_mock(tmp_path, mode="build", inspected_id=inspected_id)
    assert result.returncode != 0
    assert b"PRECHECK_FAILED" in result.stderr
    assert not (tmp_path / "backup").exists()
    assert not (tmp_path / "image.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize("missing", ["file-target", "image"])
def test_build_rejects_missing_local_base_image_before_backup(tmp_path: Path, missing: str) -> None:
    path = tmp_path / "build-base-image.id"
    if missing == "file-target":
        path.symlink_to("missing")
    else:
        path.write_text(_NEW_IMAGE)
    result, _ = _run_rollout_mock(tmp_path, mode="build", inspected_id="")
    assert result.returncode != 0
    assert not (tmp_path / "backup").exists()
    assert not (tmp_path / "image.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="本地 Linux Docker mock 验证 POSIX 发布函数")
@pytest.mark.parametrize("manifest", ["pyproject.toml", "uv.lock"])
def test_build_rejects_incompatible_local_base_image_before_backup(
    tmp_path: Path, manifest: str
) -> None:
    (tmp_path / "build-base-image.id").write_text(_NEW_IMAGE)
    result, _ = _run_rollout_mock(
        tmp_path, mode="build", incompatible_image=_NEW_IMAGE, incompatible_dependency=manifest
    )
    assert result.returncode != 0
    assert f"base-image release: server/{manifest}".encode() in result.stderr
    assert not (tmp_path / "backup").exists()
    assert not (tmp_path / "image.json").exists()


@pytest.mark.parametrize("current", ["schema2 (head)", "schema1\nschema2 (head)"])
def test_standalone_migration_rejects_a_mixed_current_revision(
    tmp_path: Path, current: str
) -> None:
    bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
    script = (REPO_ROOT / "deploy/postgres/migrate.sh").read_text(encoding="utf-8")
    check = script[script.index('HEADS_OUTPUT="') :]
    harness = r"""
set -euo pipefail
.venv/bin/alembic() {
    if [[ "$1" == heads ]]; then echo 'schema2 (head)'; else printf '%s\n' "$current"; fi
}
current="$1"
"""
    result = subprocess.run(
        [bash, "-c", harness + check, "test", current],
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == (70 if "\n" in current else 0), result.stderr


@pytest.mark.parametrize(
    "flags", [[], ["--maintenance"], ["--confirm-files"], ["--maintenance", "--confirm-files"]]
)
def test_release_requires_explicit_maintenance_and_confirmation_channel(flags: list[str]) -> None:
    bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    guard = script[: script.index('ROOT="/opt/')]
    result = subprocess.run(
        [bash, "-c", guard, "test", "--commit", "a" * 40, *flags],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == (0 if len(flags) == 2 else 2)


@pytest.mark.parametrize(
    ("flags", "valid"),
    [
        (["--maintenance", "--local-backup", "a" * 64], True),
        (["--local-backup", "a" * 64], False),
        (["--maintenance", "--local-backup"], False),
        (["--maintenance", "--local-backup", "bad"], False),
        (["--maintenance", "--local-backup", "a" * 64, "--local-backup", "a" * 64], False),
        (["--maintenance", "--confirm-files", "--local-backup", "a" * 64], False),
    ],
)
def test_local_backup_requires_maintenance_and_reviewed_baseline(
    flags: list[str], valid: bool
) -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    guard = script[: script.index('ROOT="/opt/')]
    bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
    result = subprocess.run(
        [bash, "-c", guard, "test", "--commit", "a" * 40, *flags],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == (0 if valid else 2)


@pytest.mark.parametrize(
    "failure",
    [
        "ok",
        "schema",
        "sql",
        "empty",
        "missing",
        "duplicate",
        "wallet",
        "baseline",
        "changed",
        "substitute",
        "numeric",
        "index",
        "pending",
        "bad-facts",
        "payment",
        "after-start",
    ],
)
def test_local_backup_checks_without_confirmation(tmp_path: Path, failure: str) -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    assert script.index("check_local_backup LIVE") < script.index("mark STOP_WRITERS")
    assert script.index("pg_restore --exit-on-error") < script.index("confirm_phase PRE")
    harness = r"""
set -Eeuo pipefail
cd "$1"
failure="$2"
SCRIPT_DIR="$3"
BACKUP=backup
mkdir "$BACKUP"
CURRENT_HEAD_BEFORE=same
IMAGE_DB_HEAD=same
if [[ $failure == schema ]]; then IMAGE_DB_HEAD=changed; fi
LOCAL_BASELINE=$(printf 'a%.0s' {1..64})
if [[ $failure == numeric ]]; then LOCAL_BASELINE=$(printf '1%.0s' {1..64}); fi
mark() { echo "$1" >> events; }
compose() {
    cat >/dev/null
    case "$failure" in sql) return 1;; empty) return 0;; esac
    echo "billing_without_user|162"
    echo "legacy_consumption_rows|14"
    echo "source_kind_present|7"
    echo "rewrite_binding_present|2"
    echo "terminal_unresolved_total|79"
    echo "wallet_available_difference_review_opening|0"
    echo "pending_unresolved_total|0"
    for i in {1..32}; do echo "check_$i|0"; done
    case "$failure" in
        missing) ;;
        substitute) echo "unrelated_check|0";;
        duplicate) echo "check_1|0";;
        wallet) echo "wallet_reserved_difference_review_opening|1";;
        *) echo "wallet_reserved_difference_review_opening|0";;
    esac
    if [[ $failure == pending ]]; then echo "unsafe_pending|1"; else echo "unsafe_pending|0"; fi
    if [[ $failure == index ]]; then echo "invalid_indexes|1"; else echo "invalid_indexes|0"; fi
    if [[ $failure == payment || ( $failure == after-start && $phase == VERIFY ) ]]; then
        echo "payment_mismatch|1"
    else echo "payment_mismatch|0"; fi
    if [[ $failure == baseline ]]; then echo "baseline|${LOCAL_BASELINE/a/b}"
    elif [[ $failure == numeric ]]; then echo "baseline|${LOCAL_BASELINE%?}2"
    else echo "baseline|$LOCAL_BASELINE"; fi
    if [[ $failure == changed && $phase == POST ]]; then echo "facts|${LOCAL_BASELINE/a/c}"
    elif [[ $failure == bad-facts ]]; then echo "facts|short"
    else echo "facts|$LOCAL_BASELINE"; fi
}
"""
    bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
    result = subprocess.run(
        [
            bash,
            "-c",
            harness
            + _rollout_function("check_local_backup")
            + _rollout_function("confirm_phase")
            + "\ncheck_local_backup LIVE\nconfirm_phase PRE"
            + "\nconfirm_phase POST\ncheck_local_backup VERIFY",
            "test",
            str(tmp_path),
            failure,
            str(REPO_ROOT / "deploy"),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if failure == "ok":
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "events").read_text().splitlines() == [
            "CHECK_LIVE",
            "CHECK_PRE",
            "CHECK_POST",
            "CHECK_VERIFY",
        ]
        assert (
            script.index("mark VERIFY")
            < script.index("check_local_backup VERIFY")
            < script.index("mark SUCCESS")
        )
    else:
        assert result.returncode != 0
        if failure == "after-start":
            assert (tmp_path / "events").read_text().splitlines()[-1] == "CHECK_VERIFY"
        elif failure != "changed":
            assert "CHECK_PRE" not in (tmp_path / "events").read_text()


def test_backup_directory_is_private_before_writing_any_artifacts() -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    assert script.index('mkdir -m 0700 "$BACKUP"') < script.index('cp -a "$COMPOSE"')


@pytest.mark.parametrize("approval", ["both", "pre-only", "wrong-sha", "expired"])
def test_noninteractive_confirmation_requires_a_new_phase_specific_submission(
    tmp_path: Path, approval: str
) -> None:
    bash = r"C:\Program Files\Git\bin\bash.exe" if sys.platform == "win32" else "bash"
    harness = r"""
set -Eeuo pipefail
cd "$1"
mode="$2"
umask 077
BACKUP=backup
mkdir "$BACKUP"
CONFIRM_FILES=1
RELEASE_SHA=1234567890123456789012345678901234567890
CURRENT_HEAD_BEFORE=old
IMAGE_DB_HEAD=new
mark() { echo "$1" >> status; }
sleep() {
    if [[ "$mode" == expired || ( "$mode" == pre-only && "$phase" == POST ) ]]; then
        SECONDS=$deadline
    elif [[ "$mode" == wrong-sha ]]; then
        echo "PRE stale" > "$file"
    else
        printf '%s %s\n' "$phase" "$RELEASE_SHA" > "$file"
    fi
}
"""
    result = subprocess.run(
        [
            bash,
            "-c",
            harness
            + _rollout_function("confirm_phase")
            + "\nconfirm_phase PRE\nconfirm_phase POST",
            "test",
            tmp_path.as_posix(),
            approval,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
    )
    assert (result.returncode == 0) == (approval == "both"), result.stderr
    assert (tmp_path / "status").read_text().splitlines() == (
        ["WAIT_PRE", "WAIT_POST"] if approval in {"both", "pre-only"} else ["WAIT_PRE"]
    )
    files = list(tmp_path.glob("backup/confirm-*/approved"))
    assert len(files) == {"both": 2, "pre-only": 1, "wrong-sha": 1, "expired": 0}[approval]


def test_customer_git_rollout_requires_an_exact_revision_before_any_mutation() -> None:
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    assert (
        'REPO_URL="${VIDEO_REPLICA_GIT_REPO_URL:-'
        'https://github.com/z7hh2s48ct-cmyk/xiangshu-video-replica}"'
    ) in script
    assert '[[ "$RELEASE_SHA" =~ ^[0-9a-f]{40}$ ]]' in script
    assert 'git -C "$SOURCE" fetch --depth=1 origin "$RELEASE_SHA"' in script
    assert '[[ "$(git -C "$SOURCE" rev-parse HEAD)" == "$RELEASE_SHA" ]]' in script
    assert 'git -C "$SOURCE" diff --quiet' in script
    assert "mark PREFLIGHT" in script
    runtime = script[script.index('cd "$ROOT"') :]
    assert runtime.index("mark PREFLIGHT") < runtime.index("compose up")


def test_customer_git_rollout_builds_web_and_preserves_database_rollback_evidence() -> None:
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    assert "npm ci --ignore-scripts" in script
    # CW-019：客户与管理是两个独立制品，发布链必须一次构建两个并跑排除断言。
    # 原 needle "npm run build --workspace client" 只产出 client/dist，会让
    # /admin 在合并后首次发布时静默 500。
    assert "npm run build:all" in script
    assert "npm run verify:customer-bundle" in script
    assert 'NODE_BUILD_IMAGE="node:24-bookworm-slim"' in script
    assert 'docker image inspect "$NODE_BUILD_IMAGE"' in script
    assert 'docker run --rm -v "$SOURCE:/workspace"' in script
    assert 'require_command "node"' not in script
    assert 'require_command "npm"' not in script
    assert "pg_dump -Fc" in script
    assert "FAILED_MAINTENANCE" in script
    assert "FAILED_STOP_UNCONFIRMED" in script
    assert "trap 'on_exit" in script
    assert "VIDEO_REPLICA_DATABASE_URL=" not in script
    assert "postgresql://" not in script
    assert "print(hashlib.sha256(json.dumps(" in _rollout_function("environment_state")
    assert "VIDEO_REPLICA_SETTINGS_KEY" not in script


def test_customer_git_rollout_injects_the_cloud_admin_origin() -> None:
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    assert 'PUBLIC_ORIGIN="https://video.zszhj.cn"' in script
    assert '-e "VITE_CLOUD_ADMIN_ORIGIN=$PUBLIC_ORIGIN"' in script


def test_customer_git_rollout_only_rolls_optional_services_when_configured() -> None:
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    assert "OPTIONAL_SERVICES=(worker-viral worker-publish)" in script
    assert "configured=$(compose config --services)" in script
    assert 'SERVICES+=("$service")' in script
    assert 'WORKER_SERVICES+=("$service")' in script
    assert 'for service in "${WORKER_SERVICES[@]}"; do' in script


def test_customer_git_rollout_only_accepts_the_running_image_head() -> None:
    script = (REPO_ROOT / "deploy/customer-git-rollout.sh").read_text(encoding="utf-8")
    assert '"$CURRENT_HEAD_BEFORE" == "$OLD_IMAGE_DB_HEAD"' in script
    assert "CURRENT_HEAD_BEFORE=$(database_head)" in script
    assert "tail -n 1" not in script
    assert '[[ "$(single_head "$CURRENT_OUTPUT")" == "$IMAGE_DB_HEAD" ]]' in script


def test_customer_git_rollout_ignores_only_root_package_version_metadata() -> None:
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    assert "dependency_manifest_hash" in script
    assert "format_path = sys.argv[2]" in script
    assert 'if format_path.endswith("pyproject.toml"):' in script
    assert 'package["name"] != "video-replica-api"' in script
    assert 'dependency_manifest_hash "$SOURCE/$dependency_file" "$dependency_file"' in script
    assert 'dependency_manifest_hash - "$dependency_file"' in script
    assert "Python dependency change requires a base-image release" in script


def test_customer_git_rollout_ships_admin_artifact_in_the_same_release_run() -> None:
    """CW-019：管理制品必须与客户制品同 SHA 同轮替换，且备份保留供人工核验。

    本脚本是仓库里唯一的客户站部署可执行路径。拆分后 nginx 从 $ADMIN_SITE 提供
    /admin/，若脚本不产出、不备份、不同轮替换 dist-admin，合并后首次发布仍会照常
    打印 SUCCESS，而 /admin 静默 500——失败发生在脚本的成功判据之外，故必须由
    断言锁住，不能只靠人工评审。
    """
    script = (REPO_ROOT / "deploy" / "customer-git-rollout.sh").read_text(encoding="utf-8")

    # 管理站与客户站并列，且暂存目录同样按 release SHA + STAMP 命名（同轮）
    assert 'ADMIN_SITE="${SITE}-admin"' in script
    assert 'STAGE_ADMIN_SITE="$ROOT/admin-site-git-$SHORT_SHA-$STAMP"' in script
    # 在备份和停写之前，从同一轮构建产物生成清单并检查两站暂存目录。
    preflight = script[script.index("mark PREFLIGHT") : script.index("mark BACKUP")]
    assert 'CUSTOMER_MANIFEST=$(static_manifest "$SOURCE/client/dist" "$STAGE_SITE")' in preflight
    assert (
        'ADMIN_MANIFEST=$(static_manifest "$SOURCE/client/dist-admin" "$STAGE_ADMIN_SITE")'
        in preflight
    )
    assert 'check_static_sites "$STAGE_SITE" "$STAGE_ADMIN_SITE"' in preflight
    assert 'EXPECTED_ASSET=$(entry_asset "$STAGE_SITE")' in preflight
    assert 'EXPECTED_ADMIN_ASSET=$(entry_asset "$STAGE_ADMIN_SITE")' in preflight
    assert script.index("mark BACKUP") < script.index("mark STOP_WRITERS")
    # 备份与回滚：归档存在才恢复（首次引入 dist-admin 的发布没有前一版可回滚）
    assert 'tar -czf "$BACKUP/admin-site-before.tar.gz" -C "$ADMIN_SITE" .' in script
    assert 'sha256sum "$BACKUP/admin-site-before.tar.gz" >> "$BACKUP/BACKUP-SHA256SUMS"' in script
    # 同一轮发布紧随客户站替换管理站，维护窗口内保持外部流量关闭。
    assert 'cp -a "$STAGE_ADMIN_SITE"/. "$ADMIN_SITE"/' in script
    assert script.index('cp -a "$STAGE_SITE"/. "$SITE"/') < script.index(
        'cp -a "$STAGE_ADMIN_SITE"/. "$ADMIN_SITE"/'
    )
    # 两站入口及公开静态文件必须全部经过 HTTP 内容核验才能报告成功。
    assert (
        "\nverify_public_static\n"
        in script[script.index("mark VERIFY") : script.index("mark SUCCESS")]
    )
    assert "ADMIN_SITE=%s\\nADMIN_ASSET=%s" in script
    # 暂存残留会让 cp -a 混入上一轮字节，precheck 必须拒绝
    assert '! -e "$STAGE_ADMIN_SITE"' in script
