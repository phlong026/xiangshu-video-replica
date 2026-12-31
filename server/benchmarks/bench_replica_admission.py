"""复刻受理基准。复用一次总价验收夹具，在本机隔离库计时公开路由与提交。"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
from typing import Any

import bench_kit as bk
import psycopg
import test_replica_pipeline_single_confirmation_e2e as e2e
from bench_api import _meta
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.customer_fence import get_business_db
from app.replica_pipeline_routes import router


def run_source(
    client: TestClient, dsn: str, source: str, iterations: int, warmup: int
) -> dict[str, Any]:
    upload = source == "upload"
    if upload:
        project, video, person = e2e._seed_uploaded_source(
            dsn, duration_seconds=15, source_content=b"fixture"
        )
        route = "/api/viral/replica-pipelines/upload"
        fields = {"project_id": project, "source_asset_id": video}
    else:
        video, person = e2e._seed_case(dsn, duration_seconds=15)
        route = "/api/viral/replica-pipelines"
        fields = {"platform": "douyin", "video_id": video}
    samples: dict[str, list[dict[str, Any]]] = {"start": [], "replay": []}
    sql: dict[str, list[str]] = {}
    with psycopg.connect(dsn) as raw:
        for index in range(iterations + warmup):
            key = f"bench-{source}-{index}"
            quote = client.post(
                "/api/viral/replica-total-quote",
                json={
                    "platform": "upload" if upload else "douyin",
                    "video_id": video,
                    "project_id": project if upload else None,
                    "character_version_id": person,
                    "idempotency_key": key,
                },
            ).json()
            assert quote["totalCredits"] == 24
            payload = {
                **fields,
                "character_version_id": person,
                "idempotency_key": key,
                "preprocess_acknowledged": True,
                "total_quote_token": quote["quoteToken"],
                "max_total_credits": quote["totalCredits"],
            }
            for step in samples:
                sample = bk.timed_request(client, "POST", route, json=payload)
                response = sample.pop("response").json()
                assert sample["status"] == 202 and response["replay"] == (step == "replay")
                if step == "start":
                    pipeline = response
                else:
                    assert response == {**pipeline, "replay": True}
                assert sql.setdefault(step, list(bk._records)) == bk._records
                if index >= warmup:
                    samples[step].append(sample)
            with raw.transaction():
                detail, name = raw.execute(
                    "SELECT t.stage_detail,p.name FROM replica_pipeline_tasks t "
                    "JOIN projects p ON p.id=t.project_id WHERE t.id=%s",
                    (pipeline["id"],),
                ).fetchone()
                assert detail["totalAuthorization"]["totalCredits"] == 24
                if upload:
                    assert pipeline["projectId"] == project
                    assert detail["sourceDurationMs"] == 15000
                    assert detail["sourceTitle"] == "四人看乡墅-15秒" and name == "终态 MP4 验收"
                else:
                    assert detail["sourceTitle"] == name == "一次授权验收素材"
                raw.execute(
                    "UPDATE replica_pipeline_tasks SET status='CANCELLED' WHERE id=%s",
                    (pipeline["id"],),
                )
    assert e2e._wallet(dsn) == (10000, 0)
    return {
        "summary": {step: bk.summarize(rows) for step, rows in samples.items()},
        "samples": samples,
        "sql": sql,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=100)
    parser.add_argument("--warmup", type=int, default=10)
    args = parser.parse_args()
    dsn = bk.prepare_bench_database()
    os.environ["VIDEO_REPLICA_SETTINGS_KEY"] = e2e.SETTINGS_KEY
    actor = e2e.actor.__wrapped__()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_business_db] = lambda: e2e._RouteDb(dsn, actor)
    result = {
        "meta": _meta(args.iterations, args.warmup),
        "hashes": {
            name: hashlib.sha256((bk.SERVER_DIR / name).read_bytes()).hexdigest()
            for name in (
                "app/replica_pipeline_routes.py",
                "app/replica_pipeline_confirm.py",
                "benchmarks/bench_replica_admission.py",
            )
        },
        "openapi": app.openapi(),
    }
    with TestClient(app) as client:
        for source in ("catalog", "upload"):
            result[source] = run_source(client, dsn, source, args.iterations, args.warmup)
    bk.write_result(args.out, result)


if __name__ == "__main__":
    main()
