"""一键复刻内部时序基准（PERF-BASELINE-20261225）。

用生产同款 Worker 轮次（存储配置读取 → 节流扫描 → ``run_pg_worker_once``，空闲
1 秒）驱动一条真实的一键复刻编排任务，记录每个阶段的起止、子任务的排队与执行
时长，以及「子任务已完成、父编排还在等下次轮询」的空等时长。供应商一律注入
本地替身：

- ``--provider-delay`` 缺省为零延迟：量到的是**纯内部开销**（轮询退避、Worker
  空转、ffmpeg、SQL 往返）——任何优化都绕不开的下界；
- ``--provider-delay analysis=90,image=60,video=300,qc=47``：按生产量级给替身加
  延迟，用来看内部开销在真实端到端时间里占多少。

每轮运行都重建隔离库，输入、幂等键、替身输出完全相同，结果可逐次对比。四个
Worker 线程共用一个进程内的连接池；生产是四个单线程进程，领取路径只依赖数据库
行锁，两者等价（差别只在按进程节流的维护扫描次数）。

用法（仓库 server/ 目录）::

    python benchmarks/bench_pipeline.py --runs 3 --workers 4 \
        --out benchmarks/results/pipeline-baseline.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_kit as bk  # noqa: E402
import psycopg  # noqa: E402

E2E_MODULE = "bench_e2e_fixtures"
DURATION_SECONDS = 15
TERMINAL = frozenset(
    {"DELIVERED", "DELIVERED_PARTIAL", "FAILED", "CANCELLED", "EXPIRED", "NEEDS_REVIEW"}
)


# --------------------------------------------------------------------------- 替身


def _load_e2e_module() -> Any:
    """复用一次总价验收用例的夹具与替身（同一份播种逻辑，不另抄一份）。"""
    path = bk.SERVER_DIR / "tests" / "test_replica_pipeline_single_confirmation_e2e.py"
    spec = importlib.util.spec_from_file_location(E2E_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[E2E_MODULE] = module
    spec.loader.exec_module(module)
    return module


class Tracker:
    """累计被包方法的调用次数与活跃时长（秒）。"""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}
        self.active_seconds = 0.0


def _attach(tracker: Tracker, instance: Any, delays: dict[str, float]) -> None:
    """在实例上替换指定方法，加固定延迟并计时。

    只改实例属性而不包一层代理：生产代码用 ``isinstance`` 选择同步/异步调用
    路径，代理对象会让替身走错分支。
    """
    for name, delay in delays.items():
        if not hasattr(instance, name):
            # 同一类替身在不同链路被调到的方法不同；本次没走到的直接跳过。
            continue
        original = getattr(instance, name)
        setattr(instance, name, _timed(tracker, name, delay, original))


def _timed(
    tracker: Tracker, name: str, delay: float, call: Callable[..., Any]
) -> Callable[..., Any]:
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            if delay > 0:
                time.sleep(delay)
            return call(*args, **kwargs)
        finally:
            tracker.active_seconds += time.perf_counter() - started
            tracker.calls[name] = tracker.calls.get(name, 0) + 1

    return wrapped


def _delayed_subclass(base: type, name: str, tracker: Tracker, delay: float) -> type:
    """给冻结 dataclass 替身生成一个覆盖了单个方法的子类（实例属性写不进去）。"""
    original = getattr(base, name)

    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return _timed(tracker, name, delay, lambda *a, **k: original(self, *a, **k))(
            *args, **kwargs
        )

    return type(base.__name__, (base,), {name: method})


def _parse_delays(raw: list[str]) -> dict[str, float]:
    delays: dict[str, float] = {}
    for item in raw:
        name, _, value = item.partition("=")
        delays[name.strip()] = float(value)
    return delays


def _build_providers(
    e2e: Any,
    *,
    storyboard: dict[str, Any],
    candidate: bytes,
    simulated_result: bytes,
    delays: dict[str, float],
) -> tuple[dict[str, Any], Tracker, Tracker]:
    """组装与一次总价验收用例相同的替身集合；返回 (worker 入参, 供应商计时, 抽帧计时)。"""
    from app.analysis import FakeGemini
    from app.generation import FakeH3Provider
    from app.source_frames import FFmpegSourceFrameExtractor

    provider, ffmpeg = Tracker(), Tracker()
    inspector = e2e._GroupQualityInspector()
    image = e2e._GroupImageProvider(candidate, frame_case="normal")
    extraction = FFmpegSourceFrameExtractor()
    analysis = FakeGemini(analysis_json=json.dumps(storyboard, ensure_ascii=False))
    video = _delayed_subclass(
        FakeH3Provider, "create_image_to_video", provider, delays.get("video", 0.0)
    )(result_content=simulated_result)
    # 拆解走哪个入口取决于分镜表模式；两个入口都挂上，本次没走到的不会被计时。
    _attach(
        provider,
        analysis,
        {
            "analyze": delays.get("analysis", 0.0),
            "analyze_replica_storyboard": delays.get("analysis", 0.0),
            "analyze_replica_prompt": delays.get("analysis", 0.0),
        },
    )
    # 出图拆成「提交 + 轮询」两步，合计延迟与供应商一次调用相当。
    _attach(
        provider,
        image,
        {"submit_edit": delays.get("image", 0.0) / 2, "poll_edit": delays.get("image", 0.0) / 2},
    )
    _attach(provider, inspector, {"inspect_candidate": delays.get("qc", 0.0)})
    _attach(provider, inspector, {"inspect_source_frame_candidates": delays.get("qc", 0.0)})
    # ffmpeg 抽帧是内部工作而不是供应商等待，单独计时。
    _attach(ffmpeg, extraction, {"extract": 0.0})
    return (
        {
            "analysis_provider": analysis,
            "image_provider": image,
            "first_frame_quality_inspector": inspector,
            "source_frame_extractor": extraction,
            "source_frame_quality_inspector": inspector,
            "generation_provider": video,
            "video_frame_extractor": e2e._fake_video_frames,
        },
        provider,
        ffmpeg,
    )


# --------------------------------------------------------------------------- Worker


def _use_fake_storage(storage: Any) -> None:
    """存储一律用内存替身：按库里合成 COS 配置建真适配器会去连真实域名。

    只替换「按配置构造适配器」这一个工厂，各调用点的连接与事务边界原样保留。
    """
    from app import media_routes

    media_routes.get_media_storage = lambda conn: storage  # type: ignore[assignment]
    media_routes.storage_for_asset = lambda conn, storage_uri: storage  # type: ignore[assignment]
    media_routes.get_request_media_storage = lambda: storage  # type: ignore[assignment]


def _record_drives(events: list[dict[str, Any]]) -> None:
    """包住生产驱动调用点：每次驱动记下进出状态与耗时。"""
    from app import generation_worker

    original = generation_worker._drive_replica_pipeline

    def recorded(conn: Any, lease: Any) -> str:
        started = time.perf_counter()
        result = original(conn, lease)
        events.append(
            {
                "mono": started,
                "status": lease.status,
                "stage": lease.stage,
                "result": result,
                "elapsed_ms": (time.perf_counter() - started) * 1000.0,
            }
        )
        return result

    generation_worker._drive_replica_pipeline = recorded  # type: ignore[assignment]


def _worker_loop(
    *,
    worker_id: str,
    storage: Any,
    providers: dict[str, Any],
    idle_seconds: float,
    stop: threading.Event,
    counters: dict[str, int],
) -> None:
    """与生产 run_pg_worker_round 同序：存储配置 → 节流扫描 → 一轮任务。"""
    from app.db_pg import pg_transaction
    from app.db_portable import BusinessConnection
    from app.generation_worker import (
        dispatch_alert_digest_throttled,
        reclaim_expired_content_objects_throttled,
        run_pg_worker_once,
    )
    from app.media_routes import get_media_storage

    while not stop.is_set():
        processed = 0
        try:
            with pg_transaction() as raw_conn:
                conn = BusinessConnection.postgres(raw_conn)
                asset_storage = get_media_storage(conn)
            reclaim_expired_content_objects_throttled(asset_storage)
            dispatch_alert_digest_throttled()
            processed = run_pg_worker_once(
                worker_id=worker_id,
                storage=asset_storage,
                generation_storage=asset_storage,
                first_frame_storage=asset_storage,
                max_tasks=None,
                **providers,
            )
        except Exception:  # noqa: BLE001 - 基准进程里任何一轮异常都要留痕后继续
            logging.exception("bench worker round failed")
        counters["rounds"] += 1
        counters["tasks"] += int(processed)
        if processed == 0:
            deadline = time.monotonic() + idle_seconds
            while not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.2, remaining))


# --------------------------------------------------------------------------- HTTP 受理


@contextmanager
def _pipeline_client(e2e: Any, dsn: str) -> Iterator[Any]:
    """与验收用例相同的路由级客户端：真实路由与 SQL，只替换会话注入。"""
    import os

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth import CurrentUser, get_current_user_short_tx, get_read_database
    from app.customer_fence import get_business_db
    from app.db_portable import BusinessConnection
    from app.first_frame_routes import router as first_frame_router
    from app.replica_pipeline_routes import router

    app = FastAPI()
    app.include_router(router)
    app.include_router(first_frame_router)
    os.environ["VIDEO_REPLICA_SETTINGS_KEY"] = e2e.SETTINGS_KEY
    actor = CurrentUser(
        id=e2e.ACTOR_ID, username=e2e.ACTOR_ID, display_name="基准用户", role="customer"
    )

    @contextmanager
    def read_test_database() -> Iterator[BusinessConnection]:
        with psycopg.connect(dsn) as raw:
            yield BusinessConnection.postgres(raw)

    app.dependency_overrides[get_current_user_short_tx] = lambda: actor
    app.dependency_overrides[get_business_db] = lambda: e2e._RouteDb(dsn, actor)
    app.dependency_overrides[get_read_database] = read_test_database
    bk.quiet_logging()
    with TestClient(app) as client:
        yield client


def _start_pipeline(e2e: Any, client: Any, storage: Any, dsn: str, reference: bytes) -> str:
    project_id, source_asset_id, character_version_id = e2e._seed_uploaded_source(
        dsn, duration_seconds=DURATION_SECONDS, source_content=reference
    )
    storage.put_object(f"reference-{DURATION_SECONDS}s.mp4", reference, content_type="video/mp4")
    for view in e2e.REQUIRED_CHARACTER_VIEW_TYPES:
        storage.put_object(
            f"characters/{character_version_id}/{view.lower()}.png",
            b"\x89PNG\r\n\x1a\ncharacter-reference",
            content_type="image/png",
        )
    idempotency_key = f"bench-single-total-upload-{DURATION_SECONDS}"
    quote = client.post(
        "/api/viral/replica-total-quote",
        json={
            "platform": "upload",
            "video_id": source_asset_id,
            "project_id": project_id,
            "character_version_id": character_version_id,
            "idempotency_key": idempotency_key,
        },
    )
    if quote.status_code != 200:
        raise RuntimeError(f"quote failed: {quote.status_code} {quote.text[:300]}")
    total = quote.json()["totalCredits"]
    started = client.post(
        "/api/viral/replica-pipelines/upload",
        json={
            "character_version_id": character_version_id,
            "idempotency_key": idempotency_key,
            "preprocess_acknowledged": True,
            "total_quote_token": quote.json()["quoteToken"],
            "max_total_credits": total,
            "project_id": project_id,
            "source_asset_id": source_asset_id,
        },
    )
    if started.status_code != 202:
        raise RuntimeError(f"start failed: {started.status_code} {started.text[:300]}")
    return str(started.json()["id"])


# --------------------------------------------------------------------------- 时序


def _pipeline_status(dsn: str, pipeline_id: str) -> str:
    with psycopg.connect(dsn, connect_timeout=5) as raw:
        row = raw.execute(
            "SELECT status FROM replica_pipeline_tasks WHERE id = %s", (pipeline_id,)
        ).fetchone()
    return str(row[0]) if row else "MISSING"


def _fetch_timeline(dsn: str, pipeline_id: str) -> dict[str, Any]:
    with psycopg.connect(dsn) as raw:
        pipeline = raw.execute(
            "SELECT status, stage, import_task_id, analysis_task_id, first_frame_task_id, "
            "batch_id, stage_detail, next_poll_at FROM replica_pipeline_tasks WHERE id = %s",
            (pipeline_id,),
        ).fetchone()
        assert pipeline is not None
        detail = pipeline[6] or {}
        first_frame = detail.get("firstFrame") if isinstance(detail.get("firstFrame"), dict) else {}
        source_frame_ids = [
            first_frame[key]
            for key in ("sourceFrameTaskId", "sourceFrameFallbackTaskId")
            if isinstance(first_frame.get(key), str)
        ]

        def rows(table: str, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
            records = raw.execute(
                f"SELECT id, status, created_at, started_at, completed_at FROM {table} "
                f"WHERE {where}",
                params,
            ).fetchall()
            return [
                dict(
                    zip(
                        ("id", "status", "created_at", "started_at", "completed_at"), r, strict=True
                    )
                )
                for r in records
            ]

        return {
            "status": pipeline[0],
            "subtasks": {
                "import": rows("viral_import_tasks", "id = %s", (pipeline[2],))
                if pipeline[2]
                else [],
                "analysis": rows("analysis_tasks", "id = %s", (pipeline[3],))
                if pipeline[3]
                else [],
                "source_frame": rows("source_frame_tasks", "id = ANY(%s)", (source_frame_ids,)),
                "first_frame": rows("first_frame_tasks", "id = %s", (pipeline[4],))
                if pipeline[4]
                else [],
                "generation": rows("generation_tasks", "batch_id = %s", (pipeline[5],))
                if pipeline[5]
                else [],
            },
        }


def _as_datetime(value: Any) -> datetime | None:
    """子任务表的时间戳是不带时区的文本（应用按 UTC 写入），父表是 timestamptz。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _analyze(
    *,
    started_epoch: float,
    ended_epoch: float,
    pipeline_id: str,
    events: list[dict[str, Any]],
    timeline: dict[str, Any],
    provider: Tracker,
    ffmpeg: Tracker,
    counters: dict[str, int],
    stat: dict[str, Any],
) -> dict[str, Any]:
    # 阶段区间：按驱动时的状态分组，从进入该状态到该状态最后一次「推进」驱动。
    # 子任务表的时间戳只有秒级精度，阶段边界一律取驱动时刻。
    groups: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        groups.setdefault(event["status"], []).append(event)
    stages: list[dict[str, Any]] = []
    cursor = started_epoch
    for status, group in groups.items():
        leaving = [event for event in group if event["result"] == "advanced"]
        end = _mono_to_epoch(leaving[-1]["mono"]) if leaving else ended_epoch
        stages.append(
            {
                "stage": status,
                "start_s": round(cursor - started_epoch, 3),
                "end_s": round(end - started_epoch, 3),
                "span_s": round(end - cursor, 3),
                "waiting_polls": sum(1 for event in group if event["result"] == "waiting"),
                "drive_ms": round(sum(event["elapsed_ms"] for event in group), 1),
            }
        )
        cursor = end
    # 轮询空等：每次「等待」驱动之后到下一次任意驱动之间的时间——父编排此时
    # 没有租约、只是 next_poll_at 还没到期。零延迟替身下它就是全部内部开销。
    poll_wait = 0.0
    for index, event in enumerate(events[:-1]):
        if event["result"] == "waiting":
            poll_wait += events[index + 1]["mono"] - event["mono"]
    advanced = [event for event in events if event["result"] == "advanced"]

    subtasks: dict[str, list[dict[str, Any]]] = {}
    for name, records in timeline["subtasks"].items():
        subtasks[name] = []
        for record in records:
            created = _as_datetime(record["created_at"])
            started = _as_datetime(record["started_at"])
            completed = _as_datetime(record["completed_at"])
            subtasks[name].append(
                {
                    "id": record["id"],
                    "status": record["status"],
                    "queued_s": _diff(started, created),
                    "exec_s": _diff(completed, started),
                    "created_at_s": _diff(created, started_epoch),
                    "completed_at_s": _diff(completed, started_epoch),
                }
            )

    return {
        "pipeline_id": pipeline_id,
        "final_status": timeline["status"],
        "wall_s": round(ended_epoch - started_epoch, 3),
        "stages": stages,
        "drives": [
            {
                "at_s": round(_mono_to_epoch(event["mono"]) - started_epoch, 3),
                "status": event["status"],
                "result": event["result"],
                "elapsed_ms": round(event["elapsed_ms"], 1),
            }
            for event in events
        ],
        "drive_calls": len(events),
        "advanced_drives": len(advanced),
        "waiting_drives": sum(1 for event in events if event["result"] == "waiting"),
        "poll_wait_s": round(poll_wait, 3),
        "work_s": round(ended_epoch - started_epoch - poll_wait, 3),
        "worker_rounds": counters["rounds"],
        "worker_tasks_processed": counters["tasks"],
        "statements": stat["statements"],
        "pg_exec_ms": round(stat["exec_ms"], 1),
        "provider_calls": dict(provider.calls),
        "provider_active_s": round(provider.active_seconds, 3),
        "ffmpeg_calls": dict(ffmpeg.calls),
        "ffmpeg_active_s": round(ffmpeg.active_seconds, 3),
        "subtasks": subtasks,
        "statement_tally": stat.get("tally", []),
    }


# perf_counter 与墙钟在同一时刻取样一次，之后所有驱动耗时都按此换算成 epoch。
_MONO0 = time.perf_counter()
_EPOCH0 = time.time()


def _mono_to_epoch(mono: float) -> float:
    return _EPOCH0 + (mono - _MONO0)


def _to_epoch(value: datetime | float | None) -> float | None:
    if value is None:
        return None
    return value.timestamp() if isinstance(value, datetime) else float(value)


def _diff(later: datetime | float | None, earlier: datetime | float | None) -> float | None:
    left, right = _to_epoch(later), _to_epoch(earlier)
    if left is None or right is None:
        return None
    return round(left - right, 3)


# --------------------------------------------------------------------------- 主流程


def run_once(
    *,
    e2e: Any,
    storage: Any,
    reference: bytes,
    simulated_result: bytes,
    delays: dict[str, float],
    workers: int,
    idle_seconds: float,
    timeout_s: float,
) -> dict[str, Any]:
    from app.analysis import FakeGemini
    from app.db_pg import close_pg_pool

    dsn = bk.create_bench_database()
    bk.migrate_bench_database()
    bk.BenchKeys().apply(dsn=dsn)
    close_pg_pool()
    storyboard = json.loads(
        FakeGemini().analyze(video_uri="fixture.mp4", duration_seconds=DURATION_SECONDS).text
    )
    for shot in storyboard["shots"]:
        shot.update(
            person_count=4, subject="最左侧穿红衣的讲解者", composition="四人同框，主讲人居左"
        )
    providers, provider_tracker, ffmpeg_tracker = _build_providers(
        e2e,
        storyboard=storyboard,
        candidate=e2e._group_picture(count=4, replace_lead=True),
        simulated_result=simulated_result,
        delays=delays,
    )
    events: list[dict[str, Any]] = []
    _record_drives(events)
    _use_fake_storage(storage)
    with _pipeline_client(e2e, dsn) as client:
        pipeline_id = _start_pipeline(e2e, client, storage, dsn, reference)
        started_epoch = time.time()
        stop = threading.Event()
        counters = {"rounds": 0, "tasks": 0}
        with bk.stat_window(top=12) as stat:
            threads = [
                threading.Thread(
                    target=_worker_loop,
                    kwargs={
                        "worker_id": f"bench-worker-{index}",
                        "storage": storage,
                        "providers": providers,
                        "idle_seconds": idle_seconds,
                        "stop": stop,
                        "counters": counters,
                    },
                    daemon=True,
                )
                for index in range(workers)
            ]
            for thread in threads:
                thread.start()
            status = "ENQUEUED"
            while time.time() - started_epoch < timeout_s:
                time.sleep(0.25)
                status = _pipeline_status(dsn, pipeline_id)
                if status in TERMINAL:
                    break
            ended_epoch = time.time()
            stop.set()
            for thread in threads:
                thread.join(timeout=30)
        timeline = _fetch_timeline(dsn, pipeline_id)
    close_pg_pool()
    return _analyze(
        started_epoch=started_epoch,
        ended_epoch=ended_epoch,
        pipeline_id=pipeline_id,
        events=events,
        timeline=timeline,
        provider=provider_tracker,
        ffmpeg=ffmpeg_tracker,
        counters=counters,
        stat=stat,
    )


def _media_fixtures(e2e: Any, root: Path) -> tuple[bytes, bytes]:
    """两段本地 MP4（参考片与替身成片）每次进程只生成一次。"""
    reference_path = root / f"reference-{DURATION_SECONDS}s.mp4"
    result_path = root / f"result-{DURATION_SECONDS}s.mp4"
    if not reference_path.exists() or not result_path.exists():
        root.mkdir(parents=True, exist_ok=True)
        e2e._write_mp4_fixture(
            reference_path,
            duration_seconds=DURATION_SECONDS,
            tone_hz=440,
            picture=e2e._group_picture(count=4, replace_lead=False),
        )
        e2e._write_mp4_fixture(
            result_path,
            duration_seconds=DURATION_SECONDS,
            tone_hz=880,
            picture=e2e._group_picture(count=4, replace_lead=True),
        )
    return reference_path.read_bytes(), result_path.read_bytes()


def _print_run(result: dict[str, Any]) -> None:
    print(
        "      drives: "
        + " | ".join(
            f"{drive['at_s']:.2f}s {drive['status']}/{drive['result']} {drive['elapsed_ms']:.0f}ms"
            for drive in result["drives"]
        ),
        flush=True,
    )
    print(
        f"  {result['pipeline_id']} → {result['final_status']} wall={result['wall_s']}s "
        f"poll_wait={result['poll_wait_s']}s work={result['work_s']}s "
        f"provider={result['provider_active_s']}s ffmpeg={result['ffmpeg_active_s']}s "
        f"waiting_drives={result['waiting_drives']} rounds={result['worker_rounds']} "
        f"stmts={result['statements']}",
        flush=True,
    )
    for stage in result["stages"]:
        print(
            f"      {stage['stage']:<20} {stage['start_s']:>7.2f}s → {stage['end_s']:>7.2f}s "
            f"span={stage['span_s']:>7.2f}s polls={stage['waiting_polls']} "
            f"drives={stage['drive_ms']:.0f}ms",
            flush=True,
        )
    for name, items in result["subtasks"].items():
        for item in items:
            print(
                f"      sub {name:<13} {item['id'][:18]} {item['status']:<12} "
                f"queued={item['queued_s']}s exec={item['exec_s']}s "
                f"done@{item['completed_at_s']}s",
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="一键复刻内部时序基准")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--idle-seconds", type=float, default=1.0)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument(
        "--provider-delay",
        action="append",
        default=[],
        metavar="NAME=SECONDS",
        help="analysis / image / video / qc，缺省全为 0（纯内部开销）",
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--fixtures-dir", type=Path, default=Path("benchmarks/.fixtures"))
    args = parser.parse_args()

    e2e = _load_e2e_module()
    from app.storage import FakeStorageAdapter

    reference, simulated_result = _media_fixtures(e2e, args.fixtures_dir)
    delays = _parse_delays(args.provider_delay)
    runs: list[dict[str, Any]] = []
    for index in range(args.runs):
        print(f"run {index + 1}/{args.runs} provider_delay={delays or 'zero'}", flush=True)
        result = run_once(
            e2e=e2e,
            storage=FakeStorageAdapter(provider="cos", bucket="single-confirmation"),
            reference=reference,
            simulated_result=simulated_result,
            delays=delays,
            workers=args.workers,
            idle_seconds=args.idle_seconds,
            timeout_s=args.timeout,
        )
        _print_run(result)
        runs.append(result)
    delivered = [run for run in runs if run["final_status"] == "DELIVERED"]
    walls = sorted(run["wall_s"] for run in delivered)
    summary = {
        "meta": {
            "runs": args.runs,
            "workers": args.workers,
            "idle_seconds": args.idle_seconds,
            "provider_delay": delays,
            "git_head": _git_head(),
        },
        "delivered": len(delivered),
        "wall_s_min": walls[0] if walls else None,
        "wall_s_median": walls[len(walls) // 2] if walls else None,
        "wall_s_max": walls[-1] if walls else None,
        "runs": runs,
    }
    print(
        f"SUMMARY delivered={summary['delivered']}/{args.runs} "
        f"wall min/median/max = {summary['wall_s_min']}/{summary['wall_s_median']}/"
        f"{summary['wall_s_max']} s",
        flush=True,
    )
    if args.out is not None:
        bk.write_result(args.out, summary)


def _git_head() -> str:
    import subprocess

    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=bk.SERVER_DIR, text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 基准元数据拿不到提交号不致命
        return "unknown"


if __name__ == "__main__":
    main()
