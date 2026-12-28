"""人物同次受理契约；数据库接口替身，不冒充 PostgreSQL 并发集成验证。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app import image_tasks, usage_billing
from app.auth import CurrentUser
from app.storage import StorageBackendUnavailable, StorageObjectNotFound


class AdmissionStore:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.requests: dict[tuple[str, str], dict[str, str]] = {}
        self.lock = threading.RLock()
        self.reservations: list[dict[str, Any]] = []


class AdmissionConnection:
    def __init__(self, store: AdmissionStore) -> None:
        self.store = store
        self.held = False
        self.row: dict[str, Any] | None = None
        self.rows: list[dict[str, Any]] = []
        self.rowcount = 0

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> AdmissionConnection:
        sql = " ".join(sql.split())
        self.row = None
        self.rows = []
        self.rowcount = 0
        if "pg_advisory_xact_lock" in sql:
            self.store.lock.acquire()
            self.held = True
        elif sql.startswith("INSERT INTO character_sheet_task_requests"):
            self.store.requests.setdefault(
                (params[0], params[1]), {"request_hash": params[2], "task_id": params[3]}
            )
        elif "SELECT request_hash, task_id FROM character_sheet_task_requests" in sql:
            self.row = self.store.requests.get((params[0], params[1]))
        elif "SELECT t.* FROM character_sheet_task_requests" in sql:
            binding = self.store.requests.get((params[0], params[1]))
            if binding:
                self.row = next((r for r in self.store.rows if r["id"] == binding["task_id"]), None)
        elif sql.startswith("SELECT * FROM character_sheet_tasks WHERE id ="):
            self.row = next((r for r in self.store.rows if r["id"] == params[0]), None)
        elif "idempotency_key = %s" in sql:
            self.row = next(
                (
                    r
                    for r in self.store.rows
                    if r["created_by_user_id"] == params[0] and r["idempotency_key"] == params[1]
                ),
                None,
            )
        elif "request_hash = %s" in sql:
            states = {"PENDING", "RUNNING"}
            if "SUBMISSION_UNCERTAIN" in sql:
                states.add("SUBMISSION_UNCERTAIN")
            self.row = next(
                (
                    r
                    for r in self.store.rows
                    if r["created_by_user_id"] == params[0]
                    and r["request_hash"] == params[1]
                    and r["status"] in states
                ),
                None,
            )
        elif sql.startswith("SELECT id, result_json, attempt FROM character_sheet_tasks"):
            self.rows = [
                row for row in self.store.rows if row["status"] == "RUNNING" and row.get("expired")
            ]
        elif "UPDATE character_sheet_tasks" in sql:
            if "SET status = 'SUBMISSION_UNCERTAIN'" in sql:
                for row in self.store.rows:
                    if row["id"] in params[0] and row["status"] == "RUNNING" and row.get("expired"):
                        row["status"] = "SUBMISSION_UNCERTAIN"
            elif "SET status = 'FAILED'" in sql and "IMAGE_TASK_SUBMISSION_EXPIRED" in sql:
                # UNCERTAIN 超窗自动转失败：fake 里的行都是「刚落库」（无时间
                # 流逝），永不命中 5 分钟窗口；窗口语义由 PG matrix 用例覆盖。
                pass
            elif "SET status = 'RUNNING'" in sql:
                self.row = next((r for r in self.store.rows if r["status"] == "PENDING"), None)
                if self.row:
                    previous_error = self.row.get("error_code")
                    self.row.update(
                        status="RUNNING",
                        attempt=self.row.get("attempt", 0) + 1,
                        locked_by=params[0],
                        error_code=None,
                    )
                    self.row = {**self.row, "previous_error_code": previous_error}
            else:
                raise AssertionError(sql)
        elif sql.startswith("INSERT INTO character_sheet_tasks"):
            fields = (
                "id",
                "project_id",
                "identity_id",
                "created_by_user_id",
                "operation",
                "source_storage_uri",
                "source_content_type",
                "source_sha256",
                "source_size_bytes",
                "idempotency_key",
                "request_hash",
                "request_json",
            )
            row = dict(zip(fields, params, strict=True), status="PENDING")
            self.store.rows.append(row)
            if "RETURNING *" in sql:
                self.row = row
            self.rowcount = 1
        else:
            raise AssertionError(sql)
        return self

    def fetchone(self) -> dict[str, Any] | None:
        return self.row

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows

    def commit(self) -> None:
        if self.held:
            self.held = False
            self.store.lock.release()

    rollback = commit


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> AdmissionStore:
    result = AdmissionStore()
    monkeypatch.setattr(
        usage_billing,
        "accept_operation",
        lambda conn, **kwargs: result.reservations.append({**kwargs, "rate_version": "original"}),
    )
    return result


def submit(store: AdmissionStore, key: str, **changes: Any) -> dict[str, Any]:
    conn = AdmissionConnection(store)
    args = dict(
        actor=CurrentUser("owner", "owner", "用户", "employee"),
        operation="CREATE",
        project_id=None,
        identity_id=None,
        display_name="人物",
        persona_name="人物",
        source_storage_uri="fake://input",
        source_content_type="image/png",
        source_sha256="a" * 64,
        source_size_bytes=100,
        idempotency_key=key,
    )
    args.update(changes)
    try:
        return image_tasks.enqueue_character_sheet_task(conn, **args)  # type: ignore[arg-type,return-value]
    finally:
        conn.rollback()


@pytest.mark.parametrize("status", ["PENDING", "RUNNING", "SUBMISSION_UNCERTAIN"])
def test_same_semantics_keep_task_and_original_reservation(
    store: AdmissionStore, status: str
) -> None:
    first = submit(store, "original")
    first["status"] = status
    before = [dict(value) for value in store.reservations]
    repeated = submit(store, "another-window-key")
    assert repeated["id"] == first["id"]
    assert store.reservations == before
    assert len(store.rows) == 1


@pytest.mark.parametrize("status", ["FAILED", "SUCCEEDED"])
def test_terminal_replay_and_explicit_new_round_are_distinct(
    store: AdmissionStore, status: str
) -> None:
    first = submit(store, "original")
    first["status"] = status
    assert submit(store, "original")["id"] == first["id"]
    assert len(store.reservations) == 1
    assert submit(store, "explicit-new-round")["id"] != first["id"]
    assert len(store.reservations) == 2


def test_changed_parameters_require_new_key_and_keep_unknown_guard_scoped(
    store: AdmissionStore,
) -> None:
    first = submit(store, "original")
    first["status"] = "SUBMISSION_UNCERTAIN"
    with pytest.raises(HTTPException) as raised:
        submit(store, "original", display_name="不同人物")
    assert raised.value.status_code == 409
    assert submit(store, "new-key", display_name="不同人物")["id"] != first["id"]
    other = CurrentUser("other-owner", "other", "另一用户", "employee")
    assert submit(store, "original", actor=other)["id"] != first["id"]


def test_two_windows_share_one_admission_and_budget(store: AdmissionStore) -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda key: submit(store, key), ["window-a", "window-b"]))
    assert results[0]["id"] == results[1]["id"]
    assert len(store.rows) == len(store.reservations) == 1


def test_model_switch_is_an_explicit_new_generation(store: AdmissionStore) -> None:
    original = submit(store, "legacy-request")
    payload = json.loads(original["request_json"])
    assert payload.pop("model") == "gpt-image-2"
    assert image_tasks.canonical_request_hash(payload) == original["request_hash"]
    assert submit(store, "legacy-request", model="gpt-image-2")["id"] == original["id"]
    with pytest.raises(HTTPException) as conflict:
        submit(store, "legacy-request", model="nano-banana-pro-2k")
    assert conflict.value.status_code == 409
    alternate = submit(store, "new-model", model="nano-banana-pro-2k")
    assert alternate["id"] != original["id"]
    assert json.loads(alternate["request_json"])["model"] == "nano-banana-pro-2k"
    assert submit(store, "another-window", model="nano-banana-pro-2k")["id"] == alternate["id"]
    assert len(store.reservations) == 2


def test_frozen_source_asset_id_is_saved_without_changing_request_fingerprint(
    store: AdmissionStore,
) -> None:
    """版本冻结的原照 ID 只随任务保存，不参与幂等指纹。

    重生/场景任务在排队期间，管理员可能给同一人补传原照；Worker 发布时必须
    用受理那一刻的 ID。指纹若把它算进去，升级前受理的同一请求会被误判为
    参数变更。
    """
    original = submit(store, "legacy-request", source_asset_id="source-a")
    payload = json.loads(original["request_json"])
    assert payload["source_asset_id"] == "source-a"
    assert (
        image_tasks.canonical_request_hash(
            {
                key: value
                for key, value in payload.items()
                if key not in {"model", "source_asset_id"}
            }
        )
        == original["request_hash"]
    )
    replay = submit(store, "another-window", source_asset_id="source-a")
    assert replay["id"] == original["id"]
    assert submit(store, "legacy-request", source_asset_id="source-a")["id"] == original["id"]


class _PreparationConnection:
    """只回答 prepare_character_sheet_task 会发出的几类查询。"""

    def __init__(
        self,
        task: dict[str, Any],
        identity: dict[str, Any] | None,
        *,
        source_matches: list[dict[str, Any]] | None = None,
    ) -> None:
        self.task = task
        self.identity = identity
        self.source_matches = source_matches or []
        self.commits = 0
        self.rows: list[dict[str, Any]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _PreparationConnection:
        sql = " ".join(sql.split())
        if sql.startswith("SELECT * FROM character_sheet_tasks WHERE id ="):
            self.row = self.task
        elif sql.startswith("SELECT id, username, display_name, role FROM users"):
            self.row = {
                "id": "owner",
                "username": "owner",
                "display_name": "用户",
                "role": "employee",
            }
        elif sql.startswith("SELECT * FROM person_identities WHERE id ="):
            self.row = self.identity
        elif sql.startswith("SELECT asset.id FROM assets AS asset"):
            self.rows = list(self.source_matches)
        else:
            raise AssertionError(sql)
        return self

    def fetchone(self) -> dict[str, Any] | None:
        return self.row

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows

    def commit(self) -> None:
        self.commits += 1


class _SourceStorage(SimpleNamespace):
    def get_object(self, key: str) -> bytes:
        return b"source-bytes"


def _prepared_task(operation: str) -> dict[str, Any]:
    return {
        "id": "task-1",
        "status": "RUNNING",
        "locked_by": "worker-1",
        "attempt": 1,
        "created_by_user_id": "owner",
        "request_json": json.dumps(
            {
                "display_name": "人物",
                "persona_name": "人物",
                "scene_description": None,
                "costume_description": None,
            }
        ),
        "source_storage_uri": "fake://bucket/source.png",
        "source_sha256": hashlib.sha256(b"source-bytes").hexdigest(),
        "source_content_type": "image/png",
        "operation": operation,
        "project_id": None,
        "identity_id": "identity-1",
    }


def _active_identity() -> dict[str, Any]:
    return {
        "id": "identity-1",
        "status": "ACTIVE",
        "authorization_status": "AUTHORIZED",
        "authorization_expires_at": None,
        "source_quality_status": "PASSED",
    }


@pytest.mark.parametrize(
    "mutation",
    [
        {"authorization_expires_at": "2000-01-01T00:00:00+00:00"},
        {"authorization_status": "REVOKED"},
        {"status": "ARCHIVED"},
    ],
    ids=["expired", "revoked", "archived"],
)
@pytest.mark.parametrize("operation", ["REGENERATE", "SCENE"])
def test_worker_rechecks_authorization_before_paid_generation(
    operation: str,
    mutation: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排队期间授权到期、撤销或归档，Worker 在付费出图前拦下，供应商零调用。"""
    storage = _SourceStorage(provider="fake", bucket="bucket")
    monkeypatch.setattr(image_tasks, "require_storage_match", lambda adapter, ref: None)
    identity = {**_active_identity(), **mutation}
    conn = _PreparationConnection(_prepared_task(operation), identity)
    with pytest.raises(HTTPException) as raised:
        image_tasks.prepare_character_sheet_task(
            conn,  # type: ignore[arg-type]
            lease=image_tasks.ImageTaskLease("task-1", "owner", "worker-1", 1),
            storage=storage,  # type: ignore[arg-type]
            provider=SimpleNamespace(provider_name="fake"),  # type: ignore[arg-type]
            quality_inspector=SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert raised.value.status_code == 409
    assert raised.value.detail["code"] == "CHARACTER_SHEET_IDENTITY_NOT_ACTIVE"
    assert conn.commits == 0


def test_worker_create_task_does_not_consult_identity_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新建人物的任务没有既有身份，不受授权复核影响。"""
    monkeypatch.setattr(image_tasks, "require_storage_match", lambda adapter, ref: None)
    task = _prepared_task("CREATE")
    task["identity_id"] = None
    conn = _PreparationConnection(task, None)
    prepared = image_tasks.prepare_character_sheet_task(
        conn,  # type: ignore[arg-type]
        lease=image_tasks.ImageTaskLease("task-1", "owner", "worker-1", 1),
        storage=_SourceStorage(provider="fake", bucket="bucket"),  # type: ignore[arg-type]
        provider=SimpleNamespace(provider_name="fake"),  # type: ignore[arg-type]
        quality_inspector=SimpleNamespace(),  # type: ignore[arg-type]
    )
    assert prepared.operation == "CREATE"


def _legacy_regenerate_task() -> dict[str, Any]:
    """升级前受理的任务：payload 没有 source_asset_id 与 model。"""
    task = _prepared_task("REGENERATE")
    task["request_json"] = json.dumps({"display_name": "人物", "persona_name": "人物"})
    return task


def _prepare(
    conn: _PreparationConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> image_tasks.CharacterSheetTaskPrepared:
    monkeypatch.setattr(image_tasks, "require_storage_match", lambda adapter, ref: None)
    return image_tasks.prepare_character_sheet_task(
        conn,  # type: ignore[arg-type]
        lease=image_tasks.ImageTaskLease("task-1", "owner", "worker-1", 1),
        storage=_SourceStorage(provider="fake", bucket="bucket"),  # type: ignore[arg-type]
        provider=SimpleNamespace(provider_name="fake"),  # type: ignore[arg-type]
        quality_inspector=SimpleNamespace(),  # type: ignore[arg-type]
    )


def test_legacy_task_resolves_source_asset_by_frozen_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧 payload 没有原照 ID：按任务冻结的哈希反查到唯一资产，发布时冻结它。"""
    conn = _PreparationConnection(
        _legacy_regenerate_task(),
        _active_identity(),
        source_matches=[{"id": "source-a"}],
    )
    prepared = _prepare(conn, monkeypatch)
    assert prepared.source_asset_id == "source-a"


def test_legacy_task_stops_when_frozen_source_cannot_be_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排队期间已补传新照且旧版本无冻结字段：不能静默冻结当前原照，付费前停止。"""
    conn = _PreparationConnection(_legacy_regenerate_task(), _active_identity(), source_matches=[])
    with pytest.raises(HTTPException) as raised:
        _prepare(conn, monkeypatch)
    assert raised.value.status_code == 409
    assert raised.value.detail["code"] == "CHARACTER_SHEET_SOURCE_UNRESOLVED"
    assert conn.commits == 0


@pytest.mark.parametrize(
    "started,cause,expected",
    [
        (False, OSError("pre-submit"), "FAILED"),
        (True, TimeoutError("after-submit"), "SUBMISSION_UNCERTAIN"),
        (True, HTTPException(502, {"failure_kind": "definitive"}), "FAILED"),
    ],
)
def test_submission_boundary_classifies_retry_safety(
    monkeypatch: pytest.MonkeyPatch, started: bool, cause: Exception, expected: str
) -> None:
    states: list[str] = []

    class FailureConnection:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            if "SET status = %s" in sql:
                states.append(params[0])
            return SimpleNamespace(fetchone=lambda: {"result_json": None}, rowcount=1)

        def commit(self) -> None:
            pass

    monkeypatch.setattr(usage_billing, "finish_source", lambda *args, **kwargs: None)
    image_tasks.fail_image_task(
        FailureConnection(),
        table="character_sheet_tasks",  # type: ignore[arg-type]
        lease=image_tasks.ImageTaskLease("task", "owner", "worker", 1),
        cause=cause,
        submission_started=started,
    )
    assert states == [expected]


def _fail_and_capture(
    monkeypatch: pytest.MonkeyPatch, *, table: str, cause: Exception
) -> tuple[Any, ...]:
    written: list[tuple[Any, ...]] = []

    class FailureConnection:
        def execute(self, sql: str, params: tuple[Any, ...]) -> Any:
            if "SET status = %s" in sql:
                written.append(params)
            return SimpleNamespace(fetchone=lambda: {"result_json": None}, rowcount=1)

        def commit(self) -> None:
            pass

    monkeypatch.setattr(usage_billing, "finish_source", lambda *args, **kwargs: None)
    image_tasks.fail_image_task(
        FailureConnection(),
        table=table,  # type: ignore[arg-type]
        lease=image_tasks.ImageTaskLease("task", "owner", "worker", 1),
        cause=cause,
        submission_started=False,
    )
    assert len(written) == 1
    return written[0]


@pytest.mark.parametrize(
    "table,expected_fragment",
    [
        ("character_sheet_tasks", "人物原照文件已丢失"),
        ("first_frame_tasks", "参考素材文件已丢失"),
    ],
)
def test_missing_source_object_is_not_reported_as_a_storage_outage(
    monkeypatch: pytest.MonkeyPatch, table: str, expected_fragment: str
) -> None:
    """读源文件时对象已不存在：重试不会变好，不能报「素材库暂不可用，请稍后重试」。"""
    status, code, message, retryable = _fail_and_capture(
        monkeypatch, table=table, cause=StorageObjectNotFound("cloud object is missing")
    )[:4]
    assert status == "FAILED"
    assert code == "IMAGE_TASK_SOURCE_MISSING"
    assert expected_fragment in str(message)
    assert "本次未扣除积分" in str(message)
    assert retryable == 0


def test_storage_outage_before_submission_keeps_the_retryable_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真正的存储故障（超时、5xx）仍是可重试的「素材库暂不可用」。"""
    status, code, message, retryable = _fail_and_capture(
        monkeypatch,
        table="character_sheet_tasks",
        cause=StorageBackendUnavailable("cloud object download failed"),
    )[:4]
    assert status == "FAILED"
    assert code == "IMAGE_TASK_STORAGE_UNAVAILABLE"
    assert "素材库暂不可用，请稍后重试" in str(message)
    assert retryable == 1


def test_expired_lease_stays_unknown_and_cannot_start_another_paid_attempt(
    store: AdmissionStore,
) -> None:
    first = submit(store, "original")
    first.update(status="RUNNING", expired=True, attempt=1)
    lease = image_tasks.acquire_character_sheet_task(AdmissionConnection(store), worker_id="next")  # type: ignore[arg-type]
    assert lease is None
    assert first["status"] == "SUBMISSION_UNCERTAIN"
    assert submit(store, "after-reload")["id"] == first["id"]
    assert len(store.reservations) == 1


def test_coalesced_key_replays_after_lost_response_and_original_completion(
    store: AdmissionStore,
) -> None:
    first = submit(store, "window-a")
    assert submit(store, "window-b-lost-response")["id"] == first["id"]
    first["status"] = "SUCCEEDED"
    # 窗口 B 没收到入队响应，恢复时只有原 key，必须继续指向 A 的已完成任务。
    assert submit(store, "window-b-lost-response")["id"] == first["id"]
    assert len(store.rows) == len(store.reservations) == 1
    with pytest.raises(HTTPException):
        submit(store, "window-b-lost-response", display_name="变更参数")
    # 已看见结果后的明确新一轮仍使用新 key，不永久按指纹复用成功结果。
    assert submit(store, "explicit-new-operation")["id"] != first["id"]


@pytest.mark.parametrize("has_nonprimary_alias", [True, False])
def test_alias_migration_refuses_lossy_downgrade(has_nonprimary_alias: bool) -> None:
    path = Path(__file__).parents[1] / "migrations/versions/20261012T0200_character_request_keys.py"
    spec = importlib.util.spec_from_file_location("character_request_key_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    dropped: list[str] = []
    queried: list[str] = []

    def query(statement: Any) -> Any:
        queried.append(str(statement))
        return SimpleNamespace(scalar=lambda: has_nonprimary_alias)

    migration.op = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), execute=query),
        execute=dropped.append,
    )
    if has_nonprimary_alias:
        with pytest.raises(RuntimeError, match="不能删除防重记录"):
            migration.downgrade()
        assert not any(statement.startswith("DROP") for statement in dropped)
    else:
        migration.downgrade()
        assert dropped[-1] == "DROP TABLE character_sheet_task_requests"
    assert "k.idempotency_key <> t.idempotency_key" in queried[0]
