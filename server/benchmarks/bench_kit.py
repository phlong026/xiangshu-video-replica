"""性能基准公共设施（PERF-BASELINE-20261225）。

只服务于 ``server/benchmarks`` 下的基准脚本与 ``tests/test_perf_budgets_pg.py``：

- 隔离库：固定名字 ``perf_bench_test``，建库 → alembic head，用完可删；
- 完整应用：``app.main:app``（真实中间件栈 + 真实客户会话鉴权），不覆写任何依赖；
- 真实客户会话：种一枚激活码 → ``POST /api/customer/activate`` → 拿 Bearer；
- SQL 计数：在 psycopg 游标处计数。pg_stat_statements 仅补充专用库的执行耗时。

基准不访问任何真实供应商：密钥运行期随机生成，外部模型与存储由各基准脚本
注入本地替身。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from typing import Any

import psycopg
from cryptography.fernet import Fernet

SERVER_DIR = Path(__file__).resolve().parent.parent
for _entry in (SERVER_DIR, SERVER_DIR / "tests"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

BENCH_DB = "perf_bench_test"
# 私有基准集群默认值（scripts/bench_pg.sh 起在本机 55433）；可用环境变量覆盖。
DEFAULT_ADMIN_DSN = "postgresql://testuser:testpass@localhost:55433/postgres"
ADMIN_DSN_ENV = "VIDEO_REPLICA_BENCH_PG_ADMIN_URL"
ACTIVATE_PATH = "/api/customer/activate"


def admin_dsn() -> str:
    return os.environ.get(ADMIN_DSN_ENV, DEFAULT_ADMIN_DSN).rsplit("/", 1)[0] + "/postgres"


def bench_dsn() -> str:
    return admin_dsn().rsplit("/", 1)[0] + f"/{BENCH_DB}"


# --------------------------------------------------------------------------- 密钥


class BenchKeys:
    """一次基准进程内稳定的合成密钥集合（运行期随机，绝不落盘）。"""

    def __init__(self) -> None:
        self.activation_hmac = secrets.token_urlsafe(48)
        self.admin_session = secrets.token_urlsafe(48)
        self.fingerprint_v1 = secrets.token_urlsafe(48)
        self.fingerprint_v2 = secrets.token_urlsafe(48)
        self.settings_fernet = Fernet.generate_key()
        self.idempotency_aead = secrets.token_bytes(32)

    def apply(self, *, dsn: str) -> None:
        from app.activation_code_service import ACTIVATION_CODE_HMAC_KEY_ENV
        from app.db_pg import DATABASE_URL_ENV

        os.environ.update(
            {
                DATABASE_URL_ENV: dsn,
                ACTIVATION_CODE_HMAC_KEY_ENV: self.activation_hmac,
                "VIDEO_REPLICA_ADMIN_SESSION_HMAC_KEY": self.admin_session,
                "VIDEO_REPLICA_DEVICE_FINGERPRINT_HMAC_KEY": self.fingerprint_v1,
                "VIDEO_REPLICA_DEVICE_FINGERPRINT_HMAC_KEY_V2": self.fingerprint_v2,
                "VIDEO_REPLICA_SETTINGS_KEY": self.settings_fernet.decode("ascii"),
                "VIDEO_REPLICA_CUSTOMER_IDEMPOTENCY_AEAD_KEY": base64.urlsafe_b64encode(
                    self.idempotency_aead
                )
                .decode("ascii")
                .rstrip("="),
                # 基准量的是请求路径本身，不让限流器把迭代次数算成滥用。
                "VIDEO_REPLICA_RATE_LIMIT_ACTIVATE_IP": "100000",
                "VIDEO_REPLICA_RATE_LIMIT_ACTIVATE_CODE": "100000",
                "VIDEO_REPLICA_RATE_LIMIT_LOGIN_IP": "100000",
                "VIDEO_REPLICA_RATE_LIMIT_LOGIN_ACCOUNT": "100000",
                "VIDEO_REPLICA_RATE_LIMIT_WINDOW_SECONDS": "300",
                "VIDEO_REPLICA_AUTH_MODE": "development",
                "VIDEO_REPLICA_ALLOW_DEV_IDENTITY_HEADER": "1",
                "VIDEO_REPLICA_VIRAL_CLIENT_DISABLED": "0",
            }
        )
        os.environ.pop("VIDEO_REPLICA_CUSTOMER_PRODUCTION", None)
        os.environ.pop("VIDEO_REPLICA_DESKTOP_USER_ID", None)


# --------------------------------------------------------------------------- 隔离库


def create_bench_database() -> str:
    """只允许重建本机专用库。普通测试使用 pg_test_kit 管理独立夹具。"""
    config = psycopg.conninfo.conninfo_to_dict(admin_dsn())
    if BENCH_DB != "perf_bench_test" or config.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("基准仅可重建本机 perf_bench_test")
    with psycopg.connect(admin_dsn(), autocommit=True, connect_timeout=5) as conn:
        if conn.info.hostaddr not in {"127.0.0.1", "::1"}:
            raise ValueError("基准连接必须使用回环地址")
        conn.execute(f'DROP DATABASE IF EXISTS "{BENCH_DB}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{BENCH_DB}"')
    with psycopg.connect(bench_dsn(), autocommit=True, connect_timeout=5) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
    return bench_dsn()


def migrate_bench_database() -> float:
    """alembic upgrade head；返回耗时秒（迁移链长度本身就是一项基线）。"""
    from pg_test_kit import upgrade_test_database_to_head

    started = time.perf_counter()
    upgrade_test_database_to_head(bench_dsn())
    return time.perf_counter() - started


def prepare_bench_database() -> str:
    """每次重建空库，避免上轮任务、会话或激活码影响下一轮结果。"""
    from app.db_pg import close_pg_pool

    close_pg_pool()
    create_bench_database()
    migrate_bench_database()
    return bench_dsn()


# --------------------------------------------------------------------------- 应用


def quiet_logging() -> None:
    """每个请求一行 JSON 访问日志会干扰计时；基准只保留 WARNING 以上。"""
    logging.basicConfig(level=logging.WARNING, force=True)
    for name in list(logging.root.manager.loggerDict):
        if name.startswith("app") or name.startswith("uvicorn"):
            logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def full_app_client() -> Iterator[Any]:
    """完整应用 + TestClient（进程内 ASGI，真实中间件与鉴权）。"""
    from fastapi.testclient import TestClient

    from app.db_pg import close_pg_pool

    close_pg_pool()
    from app.main import app

    quiet_logging()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    close_pg_pool()


# --------------------------------------------------------------------------- 客户会话

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _code(label: str) -> str:
    """由标签确定性生成一枚合规形状的激活码（基准内可复现）。"""
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest().upper()
    alphabet = "".join(_CROCKFORD[int(ch, 16)] for ch in digest)
    return f"XS04-{alphabet[0:7]}-{alphabet[7:14]}-{alphabet[14:21]}-{alphabet[21:28]}"


def activate_customer(client: Any, *, label: str) -> dict[str, str]:
    """种一枚激活码并走真实激活路由，返回 user_id/device_id/Bearer。"""
    from app.activation_code_service import compute_code_digest

    code = _code(label)
    code_id = f"bench-code-{label}"
    batch_id = f"bench-batch-{label}"
    key = os.environ["VIDEO_REPLICA_ACTIVATION_CODE_HMAC_KEY"].encode("utf-8")
    with psycopg.connect(bench_dsn(), autocommit=True, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO users (id, username, display_name, role) VALUES "
            "('admin_u', 'admin_u', 'Admin User', 'admin') ON CONFLICT (id) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO activation_code_batches "
            "(id, name, face_value_fen, unit_price_fen_snapshot, credits_snapshot, "
            "quantity, activation_expires_at, status, created_by_user_id) VALUES "
            "(%s, %s, 1500, 1000, 100, 1, '2099-01-01T00:00:00+00:00', 'OPEN', 'admin_u') "
            "ON CONFLICT (id) DO NOTHING",
            (batch_id, f"bench-batch-{label}"),
        )
        conn.execute(
            "INSERT INTO activation_codes "
            "(id, batch_id, code_digest, digest_key_version, masked_code, "
            "status, issued_at) VALUES "
            "(%s, %s, %s, 1, 'XS04-****', 'ISSUED', '2026-01-01T00:00:00+00:00') "
            "ON CONFLICT (id) DO NOTHING",
            (code_id, batch_id, compute_code_digest(code, key=key)),
        )
    response = client.post(
        ACTIVATE_PATH,
        json={
            "activation_code": code,
            "device_fingerprint": f"perf-bench-fingerprint-{label}",
            "device_name": f"Bench Device {label}",
            "device_platform": "windows",
        },
        headers={"Idempotency-Key": f"bench-activate-{label}"},
    )
    if response.status_code != 201:
        raise RuntimeError(f"基准客户激活失败，HTTP {response.status_code}")
    payload = response.json()
    assert payload.get("session_token"), "基准客户激活响应缺少会话"
    return {
        "user_id": payload["user_id"],
        "device_id": payload["device_id"],
        "session_token": payload["session_token"],
        "headers": {"Authorization": f"Bearer {payload['session_token']}"},
    }


# --------------------------------------------------------------------------- SQL 计数

# pg_transaction 每个带请求上下文的事务都先发这一句，正好当作「事务数」的标记。
_TX_MARKER = "SELECT set_config('app.request_id'"
_PGSS_HIDDEN = "%pg_stat_statements%"
_records: list[str] = []
_active = False


def counting_execute() -> Callable[..., Any]:
    """返回包了计数的 ``Cursor.execute``，由调用方装到 ``psycopg.Cursor`` 上。

    在游标处数而不是查 pg_stat_statements：CI 的 PG 夹具没有预加载该扩展，
    服务端看不到应用连接的语句；游标是本进程全部 SQL 的必经点，数出来确定且
    可移植。基准脚本直接赋值安装，回归测试用 monkeypatch 安装以便自动还原。
    """
    original = psycopg.Cursor.execute
    if getattr(original, "_bench_counting", False):
        return original  # type: ignore[return-value]

    def execute(cursor: Any, query: Any, params: Any = None, **kwargs: Any) -> Any:
        if _active:
            text = query.decode("utf-8", "replace") if isinstance(query, bytes) else str(query)
            _records.append(" ".join(text.split()))
        return original(cursor, query, params, **kwargs)

    execute._bench_counting = True  # type: ignore[attr-defined]
    return execute


def install_counter() -> None:
    psycopg.Cursor.execute = counting_execute()  # type: ignore[method-assign,assignment]


def _pgss_ready() -> psycopg.Connection | None:
    """仅重置专用库统计，不影响同实例其他数据库或普通测试夹具。"""
    if BENCH_DB != "perf_bench_test":
        return None
    conn = None
    try:
        conn = psycopg.connect(bench_dsn(), autocommit=True, connect_timeout=5)
        conn.execute(
            "SELECT pg_stat_statements_reset(0, oid, 0) FROM pg_database "
            "WHERE datname = current_database()"
        )
        conn.execute(_PGSS_SUM, (_PGSS_HIDDEN,)).fetchone()
        return conn
    except psycopg.Error as exc:
        if conn is not None:
            conn.close()
        logging.warning("基准库无法采集 SQL 耗时，保留游标计数，错误类型 %s", type(exc).__name__)
        return None


_PGSS_SUM = (
    "SELECT coalesce(sum(calls), 0), coalesce(sum(total_exec_time), 0) FROM pg_stat_statements "
    "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "AND query NOT LIKE %s"
)


def _pgss_top(limit: int) -> list[dict[str, Any]]:
    try:
        with psycopg.connect(bench_dsn(), autocommit=True, connect_timeout=5) as conn:
            rows = conn.execute(
                "SELECT calls, round(total_exec_time::numeric, 3), left(query, 200) "
                "FROM pg_stat_statements "
                "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND query NOT LIKE %s "
                "ORDER BY total_exec_time DESC LIMIT %s",
                (_PGSS_HIDDEN, limit),
            ).fetchall()
    except psycopg.Error:
        return []
    return [
        {"calls": int(r[0]), "exec_ms": float(r[1]), "query": " ".join(str(r[2]).split())}
        for r in rows
    ]


@contextmanager
def stat_window(*, top: int = 0) -> Iterator[dict[str, Any]]:
    """``with stat_window() as w:`` 结束后 w 里是窗口内的 SQL 总量。

    - ``statements`` / ``transactions`` / ``tally``：客户端计数，恒有值；
    - ``exec_ms`` / ``top``：PG 执行耗时与逐条明细，仅在服务端装了
      pg_stat_statements 时有值（否则为 0 / 空列表）。
    """
    global _active
    install_counter()
    window: dict[str, Any] = {}
    server = _pgss_ready()
    _records.clear()
    _active = True
    try:
        yield window
    finally:
        _active = False
        records = list(_records)
        tally = Counter(records)
        window["statements"] = len(records)
        window["transactions"] = sum(1 for item in records if item.startswith(_TX_MARKER))
        window["tally"] = [
            {"calls": count, "query": text[:240]} for text, count in tally.most_common()
        ]
        exec_ms = 0.0
        if server is not None:
            try:
                exec_ms = float(server.execute(_PGSS_SUM, (_PGSS_HIDDEN,)).fetchone()[1])
            except psycopg.Error:
                exec_ms = 0.0
            finally:
                server.close()
        window["exec_ms"] = exec_ms
        window["top"] = _pgss_top(top) if server is not None and top > 0 else []


def timed_request(client: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """一次请求 + 它消耗的 SQL 总量（语句数 / 事务数 / PG 执行毫秒）。"""
    with stat_window() as window:
        started = time.perf_counter()
        response = client.request(method, path, **kwargs)
        wall_ms = (time.perf_counter() - started) * 1000.0
    return {
        "status": response.status_code,
        "wall_ms": wall_ms,
        "statements": window["statements"],
        "transactions": window["transactions"],
        "exec_ms": window["exec_ms"],
        "response": response,
    }


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    if fraction == 0.5:
        return median(values)
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return ordered[index]


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    walls = [float(sample["wall_ms"]) for sample in samples]
    return {
        "n": len(samples),
        "status": sorted({sample["status"] for sample in samples}),
        "wall_ms_median": round(percentile(walls, 0.5), 3),
        "wall_ms_p95": round(percentile(walls, 0.95), 3),
        "wall_ms_min": round(min(walls), 3),
        "statements_min": min(int(sample["statements"]) for sample in samples),
        "statements_max": max(int(sample["statements"]) for sample in samples),
        "exec_ms_median": round(
            percentile([float(sample["exec_ms"]) for sample in samples], 0.5), 3
        ),
        "transactions_median": percentile(
            [float(sample["transactions"]) for sample in samples], 0.5
        ),
    }


def write_result(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
