from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from account_diagnosis_v2_fixtures import diagnosis_effects, diagnosis_principals  # noqa: F401
from fastapi import HTTPException
from test_account_diagnosis_media_analysis import storage, videos  # noqa: F401
from test_account_diagnosis_paired_pg import _prepare_fixture
from test_account_diagnosis_v2_pg import (
    V2,
    _submit,
    client,  # noqa: F401
    registration_client,  # noqa: F401
    registration_dsn,  # noqa: F401
    route_state,  # noqa: F401
)

from app import account_diagnosis_paired_worker as paired
from app.account_diagnosis_actions import (
    ActionCard,
    CalendarWeek,
    _avg_pairwise_similarity,
    build_action_cards,
    build_calendar,
    pick_reference_works,
)
from app.account_diagnosis_basic_worker import prepare_basic_payload
from app.account_diagnosis_contract import (
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    validate_report_document,
)
from app.account_diagnosis_job import (
    PHASES,
    DiagnosisLease,
    begin_external_operation,
    complete_external_operation,
    record_phase,
)
from app.account_diagnosis_media_analysis import EvidenceScope
from app.account_diagnosis_r10 import R10ReportVersion
from app.account_diagnosis_r10_publication import (
    R10PeerInputs,
    capture_r10_source,
    prepare_r10,
    read_r10,
)
from app.account_diagnosis_r10_worker import finish_r10_partial, read_published_r10
from app.account_diagnosis_scoring import DiagnosisAccount, DiagnosisSnapshot, DiagnosisVideo
from app.account_link import AccountTarget
from app.db_portable import BusinessConnection
from app.generation_worker import run_pg_worker_once

BASE = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


def _account(**overrides: object) -> DiagnosisAccount:
    values: dict[str, object] = {
        "nickname": "测试账号",
        "avatar_url": "https://cdn.example/avatar.jpg",
        "signature": "分享装修干货与户型改造经验，帮你避坑",
        "province": "浙江",
        "ip_location": "浙江",
        "unique_id": "zsj001",
        "follower_count": 50_000,
        "total_favorited": 500_000,
        "aweme_count": 100,
    }
    values.update(overrides)
    return DiagnosisAccount(**values)  # type: ignore[arg-type]


def _video(index: int, digg: int, *, days_ago: int, title: str | None = None) -> DiagnosisVideo:
    return DiagnosisVideo(
        aweme_id=f"v{index}",
        title=title or f"工地实拍 第{index}期",
        created_at=BASE - timedelta(days=days_ago),
        digg_count=digg,
        comment_count=20,
        share_count=10,
        collect_count=15,
    )


def _report_stub(tier: str = "B") -> dict[str, Any]:
    return {
        "tier": tier,
        "metrics": {
            "engagement_rate": 2.1,
            "viral_rate": 0.0,
            "publish_frequency": 0.36,
            "days_since_latest": 9,
        },
        "risks": [{"kind": "decline", "label": "衰退", "level": "medium", "evidence": "-34%"}],
        "dimensions": [
            {"key": "engagement", "score": 16, "effective_full": 30},
            {"key": "quality", "score": 10, "effective_full": 20},
            {"key": "trend", "score": 8, "effective_full": 15},
            {"key": "profile", "score": 6, "effective_full": 8},
        ],
    }


def _snapshot(**account_overrides: object) -> DiagnosisSnapshot:
    renovation = bool(account_overrides.pop("_renovation", True))
    works = tuple(
        _video(
            i,
            3000 + i * 10,
            days_ago=6 - i + 8,
            title=(f"工地实拍 第{i}期" if renovation else f"日常分享 第{i}期"),
        )
        for i in range(8)
    )
    return DiagnosisSnapshot(
        platform="douyin",
        account=_account(**account_overrides),
        videos=works,
        collected_at=BASE,
    )


def test_low_engagement_generates_p0_interact_card() -> None:
    cards = build_action_cards(_snapshot(), _report_stub())
    keys = [card.key for card in cards]
    assert "interact-hook" in keys
    card = next(c for c in cards if c.key == "interact-hook")
    assert card.priority == "P0"
    assert card.metric == "engagement_rate"
    assert card.target_value == 4.0
    # 待自查项必须明确标注"自查"，不得写成断言的事实
    assert all("自查" in item for item in card.self_checks)


def test_topic_card_and_cadence_card_generated() -> None:
    cards = build_action_cards(_snapshot(), _report_stub())
    keys = [card.key for card in cards]
    assert "topic-pool" in keys
    assert "cadence" in keys
    cadence = next(c for c in cards if c.key == "cadence")
    assert cadence.metric == "publish_frequency"
    assert cadence.target_value == 0.5


def test_profile_card_is_p2_and_skipped_when_full() -> None:
    cards = build_action_cards(_snapshot(), _report_stub())
    profile = next(c for c in cards if c.key == "profile")
    assert profile.priority == "P2"

    # 画像拿满时不生成（dimensions stub 改为满分）
    report = _report_stub()
    report["dimensions"] = [{"key": "profile", "score": 8, "effective_full": 8}] + report[
        "dimensions"
    ][:3]
    cards2 = build_action_cards(_snapshot(), report)
    assert all(c.key != "profile" for c in cards2)


def test_renovation_keyword_switches_templates() -> None:
    cards = build_action_cards(_snapshot(), _report_stub())
    hook = next(c for c in cards if c.key == "interact-hook")
    assert "厨房" in hook.steps[0]

    generic = build_action_cards(
        _snapshot(signature="分享日常", _renovation=False),
        _report_stub(),
    )
    hook2 = next(c for c in generic if c.key == "interact-hook")
    assert "厨房" not in hook2.steps[0]


def test_similarity_helper_detects_similar_titles() -> None:
    same = _avg_pairwise_similarity(["装修避坑指南", "装修避坑指南续"])
    different = _avg_pairwise_similarity(["装修避坑指南", "今天吃了火锅"])
    assert same > different


def test_reference_works_ranked_by_similarity_and_heat() -> None:
    snap = _snapshot()
    rows = [
        {"video_id": "1", "title": "工地实拍 第9期", "author": "a", "likes": 1000},
        {"video_id": "2", "title": "完全无关的内容", "author": "b", "likes": 900_000},
        {"video_id": "3", "title": "工地实拍 第10期", "author": "c", "likes": 500},
    ]
    refs = pick_reference_works(rows, snap, limit=2)
    # 相似度为主：两条同赛道（工地实拍）都应排在纯高热无关内容之前；
    # 具体先后由 相似度×8 + 热度×2 决定，不硬编码顺序。
    ids = [ref.video_id for ref in refs]
    assert "2" not in ids
    assert set(ids) == {"1", "3"}
    assert all(ref.url.startswith("https://www.douyin.com/video/") for ref in refs)
    assert all(isinstance(ref.score, float) for ref in refs)


def test_calendar_builds_two_weeks_starting_monday() -> None:
    cards = [
        ActionCard(
            key="interact-hook",
            priority="P0",
            dimension="互动健康度",
            title="互动钩子改造",
            problem="p",
            evidence=(),
            self_checks=(),
            steps=(),
            before_after=(),
            target="t",
            metric=None,
            target_value=None,
            due_week=1,
        ),
        ActionCard(
            key="profile",
            priority="P2",
            dimension="基础画像",
            title="补简介",
            problem="p",
            evidence=(),
            self_checks=(),
            steps=(),
            before_after=(),
            target="t",
            metric=None,
            target_value=None,
            due_week=2,
        ),
    ]
    weeks = build_calendar([c.to_dict() for c in cards], BASE)
    assert len(weeks) == 2
    week1_days = weeks[0].days
    assert len(week1_days) == 7
    # BASE 是周日 → 下周一 = 11-23
    assert week1_days[0]["date"] == "2026-11-23"
    # 第一条发布任务引用 P0 卡标题
    publish_tasks = [d["task"] for d in week1_days if "发布：" in d["task"]]
    assert any("互动钩子改造" in t for t in publish_tasks)
    assert isinstance(weeks[0], CalendarWeek)


def test_r10_reference_adapter_rechecks_report_scope_and_current_permission(monkeypatch) -> None:
    scope = EvidenceScope("fixture-report", "fixture-task", "wallet", "own")
    version = R10ReportVersion(reportId=scope.report_id, snapshotVersion=2)
    lease = DiagnosisLease(
        scope.task_id,
        scope.report_id,
        "fixture-lease",
        "fixture-worker",
        AccountTarget("douyin", scope.target_account_id, None),
        "initiator",
        scope.owner_id,
        "fixture-config",
        {},
    )
    snapshot = _snapshot()
    snapshot = replace(
        snapshot,
        videos=tuple(replace(work, title="一份自建房预算和费用清单") for work in snapshot.videos),
    )
    base = prepare_basic_payload(
        snapshot, lease=lease, canonical_account_id=scope.target_account_id
    )
    source = capture_r10_source(
        base, snapshot, version=version, scope=scope, actor_id=lease.actor_id
    )
    evidence = [
        DiagnosisEvidence(
            evidenceId=ref,
            platform="douyin",
            canonicalAccountId="peer",
            canonicalVideoId="peer-work",
            capturedAt=BASE,
            source="public" if ms is None else "media",
            coveredFields=fields,
            timeMs=ms,
        )
        for ref, fields, ms in (
            ("observation", ("title",), None),
            ("opening", ("frame", "opening"), 0),
            ("middle", ("frame", "middle"), 1000),
        )
    ]
    document = base.report.model_dump(mode="json")
    document.update(completeness="partial", analysisStage="reference_analysis")
    document["evidence"].extend(e.model_dump(mode="json") for e in evidence)
    document["coverage"]["referenceAnalyzed"] = 1
    frames = ["opening", "middle"]
    document["modules"]["referenceWorks"] = {
        "status": "partial",
        "missingReasons": ["REFERENCE_ANALYSIS_INSUFFICIENT"],
        "data": [
            {
                "canonicalAccountId": "peer",
                "canonicalVideoId": "peer-work",
                "title": "预算拆解",
                "evidenceRefs": ["observation", *frames],
                "findings": [
                    {
                        "kind": "inferred",
                        "text": "题材与诊断范围相关",
                        "evidenceRefs": ["observation"],
                    }
                ],
                "structure": [{"kind": "observed", "text": "前后两段", "evidenceRefs": frames}],
                "adaptable": [{"kind": "observed", "text": "分段呈现", "evidenceRefs": frames}],
            }
        ],
    }
    publication = replace(
        base,
        report=validate_report_document(document),
        grants=(
            *base.grants,
            *(
                DiagnosisEvidenceGrant(
                    scope.report_id, scope.task_id, scope.owner_id, scope.target_account_id, e
                )
                for e in evidence
            ),
        ),
    )
    peer = R10PeerInputs(
        scope, lease.actor_id, version, dict.fromkeys(frames, "observation"), lambda *_: True
    )

    def prepare(peers):
        return prepare_r10(
            publication,
            snapshot,
            version=version,
            scope=scope,
            actor_id=lease.actor_id,
            own_source=source,
            peers=peers,
        )

    delivery = prepare(peer)
    assert delivery.action_reference_refs == ("opening",)
    assert not prepare(replace(peer, actor_id="wallet")).action_reference_refs
    assert not prepare(
        replace(peer, version=version.model_copy(update={"snapshotVersion": 1}))
    ).action_reference_refs
    current = SimpleNamespace(
        version=2,
        snapshot_id="final",
        report=delivery.publication.report.model_dump(mode="json"),
    )
    monkeypatch.setattr(
        "app.account_diagnosis_r10_publication.get_task_report", lambda *args, **kwargs: current
    )

    def lookup(*, read_reference=None):
        return read_r10(
            None,
            actor_id=lease.actor_id,
            requested=version,
            saved=delivery.plan,
            read_reference=read_reference,
        )

    assert lookup(read_reference=lambda *_: True) == delivery.plan

    def revoked(conn, actor_id, snapshot, row):
        assert actor_id == lease.actor_id and snapshot is current
        if row.evidenceId == "middle":
            raise HTTPException(status_code=404)
        return True

    for reader in (None, revoked):
        result = lookup(read_reference=reader)
        assert result is not None and result.actionCards[0].referenceCoverage.actual == 0
        assert (
            "R10_REFERENCE_AUTHORIZATION_UNVERIFIED"
            in result.actionCards[0].referenceCoverage.missingReasons
        )
        assert result.actionCards[0].problem == delivery.plan.actionCards[0].problem


@pytest.mark.pg
@pytest.mark.parametrize("path", ["normal", "no-source", "resume", "resume-completed"])
def test_r10_m2_worker_persists_authorized_action_report(
    client,  # noqa: F811
    route_state,  # noqa: F811
    diagnosis_principals,  # noqa: F811
    monkeypatch,
    storage,  # noqa: F811
    videos,  # noqa: F811
    path,
) -> None:
    actors = diagnosis_principals
    headers = actors.sub_headers
    actors.set_sub_scope(client, ["account_diagnosis"])
    analysis, _, _ = _prepare_fixture("play", storage, videos, monkeypatch)
    response = _submit(client, headers, f"r10-m2-{path}")
    assert response.status_code == 202, response.text
    task_id, report_id = (response.json()[name] for name in ("taskId", "reportId"))
    report_path = f"{V2}/reports/{report_id}"
    task_path = f"{V2}/tasks/{task_id}"

    def read(version, actor=actors.sub_id):
        with psycopg.connect(route_state) as raw:
            return read_published_r10(
                BusinessConnection.postgres(raw),
                actor_id=actor,
                requested=R10ReportVersion(reportId=report_id, snapshotVersion=version),
            )

    partial = paired.finish_task
    attempts = []
    recovering = path.startswith("resume")
    prior_error = "ACCOUNT_DIAGNOSIS_FIXTURE_BENCHMARK_FAILED"

    def run_pair(connection, lease, base, snapshot):
        def coarse(collection):
            with connection() as conn:
                record_phase(conn, lease=lease, phase="benchmark", status="running", processed=0)
                call = begin_external_operation(
                    conn, lease=lease, phase="benchmark", sample_key="synthetic-coarse"
                )
                assert call.status == "new"
                complete_external_operation(
                    conn,
                    lease=lease,
                    key=call.key,
                    status="succeeded",
                    result={"syntheticCount": 0},
                    audit_ref=call.key,
                )
            return collection

        if path == "resume-completed" and attempts:
            # 模拟重领后已另行提交的上游终态，核对 R10 仍保留原错误与进度。
            with connection() as conn:
                record_phase(
                    conn,
                    lease=lease,
                    phase="benchmark",
                    status="failed",
                    processed=1,
                    target=2,
                    error_code=prior_error,
                )
                record_phase(
                    conn, lease=lease, phase="reference_analysis", status="running", processed=0
                )
        replace(analysis, search_benchmark=coarse if recovering else None)(
            connection, lease, base, snapshot
        )

    def stages():
        task = client.get(task_path, headers=headers).json()
        return {stage["name"]: stage for stage in task["stages"]}

    def finish(conn, *, lease, status, report=None, error_code=None, retryable=False):
        if status != "PARTIAL" or report is None:
            return partial(
                conn,
                lease=lease,
                status=status,
                report=report,
                error_code=error_code,
                retryable=retryable,
            )
        attempts.append(report.report.analysisStage)
        with conn.raw.transaction():
            if path == "no-source":
                conn.execute(
                    "UPDATE account_diagnosis_job_phases SET checkpoint=checkpoint-'snapshot' "
                    "WHERE task_id=%s AND position=%s",
                    (lease.task_id, PHASES.index("snapshot")),
                )
            delivered = finish_r10_partial(
                conn,
                lease=lease,
                publication=report,
                error_code=error_code,
                retryable=retryable or path != "normal",
            )
            if recovering and len(attempts) == 1:
                raise RuntimeError("受控中断，回滚尚未提交的终态")
            return delivered

    def run():
        return run_pg_worker_once(
            worker_id=f"r10-m2-{path}",
            storage=storage,
            max_tasks=1,
            diagnosis_analysis=run_pair,
        )

    monkeypatch.setattr(paired, "finish_task", finish)
    assert run() == 1
    if recovering:
        basic = client.get(report_path, headers=headers).json()
        assert (basic["reportId"], basic["snapshotVersion"]) == (report_id, 1)
        assert read(1) is None and read(2) is None
        rollback_effects = diagnosis_effects(route_state, actors.wallet_owner_id)
        assert rollback_effects.wallet == (92, 8)
        assert [row[0] for row in rollback_effects.ledger] == ["RESERVE"]
        before = stages()
        assert before["benchmark"]["status"] == "running"
        assert before["reference_analysis"]["status"] == before["synthesis"]["status"] == "pending"
        with psycopg.connect(route_state) as raw:
            assert raw.execute(
                "SELECT checkpoint FROM account_diagnosis_job_phases "
                "WHERE task_id=%s AND position=%s",
                (task_id, PHASES.index("action_plan")),
            ).fetchone() == (None,)
            raw.execute(
                "UPDATE account_diagnosis_jobs SET lease_until=now()-interval '1 second' "
                "WHERE id=%s",
                (task_id,),
            )
        assert run() == 1
        assert attempts == ["synthesis", "own_analysis"]
    else:
        assert attempts == ["synthesis"]

    result = client.get(report_path, headers=headers)
    assert result.status_code == 200, result.text
    wire = result.json()
    assert (wire["reportId"], wire["snapshotVersion"]) == (report_id, 2)
    assert "ownSource" not in result.text and "checkpoint" not in result.text
    plan = read(2)
    assert plan is not None and plan == read(2)
    task = client.get(task_path, headers=headers).json()
    assert (task["status"], task["billedCredits"]) == ("PARTIAL", 0)
    final = {stage["name"]: stage for stage in task["stages"]}
    action_phase = final["action_plan"]
    if recovering:
        assert final["own_analysis"] == before["own_analysis"]
        assert task["retryable"] is True
        expected = {
            "benchmark": ("failed", task["errorCode"], True),
            "reference_analysis": ("skipped", task["errorCode"], True),
            "synthesis": ("skipped", task["errorCode"], True),
        }
        if path == "resume-completed":
            expected["benchmark"] = ("failed", prior_error, False)
            expected["reference_analysis"] = ("failed", task["errorCode"], True)
            assert (final["benchmark"]["processed"], final["benchmark"]["target"]) == (1, 2)
        for name, details in expected.items():
            stage = final[name]
            assert (stage["status"], stage["errorCode"], stage["retryable"]) == details
    module = wire["report"]["modules"]["actionCards"]
    with psycopg.connect(route_state) as raw:
        record = raw.execute(
            "SELECT checkpoint->'r10' FROM account_diagnosis_job_phases "
            "WHERE task_id=%s AND position=%s",
            (task_id, PHASES.index("action_plan")),
        ).fetchone()[0]
        if recovering:
            assert raw.execute(
                "SELECT status,result_json FROM account_diagnosis_job_calls "
                "WHERE task_id=%s AND sample_key=%s",
                (task_id, "synthetic-coarse"),
            ).fetchall() == [("succeeded", {"syntheticCount": 0})]
    assert record["actorId"] == actors.sub_id and record["walletOwnerId"] == actors.wallet_owner_id
    assert record["plan"] == plan.model_dump(mode="json")
    assert (module["status"], module["missingReasons"]) == (plan.status, plan.missingReasons)
    if path == "no-source":
        assert record["ownSource"] is None and not plan.actionCards
        assert action_phase["status"] == "skipped" and module["data"] is None
        assert action_phase["errorCode"] == task["errorCode"]
        assert action_phase["retryable"] is True
        assert "R10_SNAPSHOT_SOURCE_UNAVAILABLE" in plan.missingReasons
    else:
        source = record["ownSource"]
        assert (source["reportId"], source["snapshotVersion"]) == (report_id, 2)
        assert len(source["works"]) == 6 and all(row["title"] for row in source["works"])
        assert action_phase["status"] == "succeeded" and action_phase["processed"] > 0
        assert action_phase["errorCode"] is None and action_phase["retryable"] is False
        assert module["data"] == [
            card.legacy_projection().model_dump(mode="json") for card in plan.actionCards
        ]
        title = next(card for card in plan.actionCards if card.actionId == "topic-pool")
        assert set(title.problem.evidenceRefs) <= {row["evidenceRef"] for row in source["works"]}
        assert "并加入同一批" in title.acceptance
        assert not title.referenceEvidenceRefs
        assert "R10_REFERENCE_AUTHORIZATION_UNVERIFIED" in title.referenceCoverage.missingReasons
        ref = title.problem.evidenceRefs[0]
        assert (
            client.get(
                f"{report_path}/evidence/{ref}?snapshotVersion=2", headers=headers
            ).status_code
            == 200
        )
    assert read(1) is None and read(2, actors.wallet_owner_id) is None
    actors.set_sub_scope(client, ["viral_data"])
    assert read(2) is None and client.get(report_path, headers=headers).status_code == 403
    effects = diagnosis_effects(route_state, actors.wallet_owner_id)
    assert effects.wallet == (100, 0) and [row[0] for row in effects.ledger] == [
        "RESERVE",
        "RELEASE",
    ]
