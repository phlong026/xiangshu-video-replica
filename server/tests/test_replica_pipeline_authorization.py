"""一次总价授权：后台执行仅使用服务端冻结的三项零售快照。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from app import replica_pipeline as rp
from app.replica_pipeline_authorization import (
    load_total_authorization,
    validate_authorized_pricing_snapshot,
)


class _Row:
    def __init__(self, value: object) -> None:
        self.value = value

    def __getitem__(self, key: object) -> object:
        assert key in (0, "parent_user_id")
        return self.value


class _Cursor:
    def __init__(self, row: _Row | None) -> None:
        self.row = row

    def fetchone(self) -> _Row | None:
        return self.row


class _Conn:
    is_postgres = True

    def __init__(self, *, parent_user_id: str | None = None) -> None:
        self.parent_user_id = parent_user_id

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> _Cursor:
        assert "SELECT parent_user_id FROM users" in sql
        return _Cursor(_Row(self.parent_user_id))


def _snapshot(
    service: str,
    *,
    unit: str,
    units: int,
    unit_credits: str,
    credits: int,
    actor: str = "actor-1",
    wallet: str = "wallet-1",
) -> dict[str, Any]:
    return {
        "service": service,
        "version": 7,
        "unit": unit,
        "units": str(units),
        "enabled": True,
        "unit_credits": unit_credits,
        "unit_rounding": "ceil",
        "credits": credits,
        "discount_basis_points": 10_000,
        "discount_rate": None,
        "discount_source": None,
        "consumption_rounding": "ceil",
        "points_per_yuan": 100,
        "free_reason": None,
        "quote_wallet_owner_id": wallet,
        "quote_actor_user_id": actor,
        "quote_max_credits": credits,
        "quote_quantity": 1,
        # 已授权长任务不再以 300s 报价 TTL 作停机条件。
        "quote_expires_at": 1,
    }


def _authorization(*, duration: int = 16) -> dict[str, Any]:
    analysis = _snapshot("analysis", unit="call", units=1, unit_credits="8", credits=8)
    first_frame = _snapshot("first_frame", unit="image", units=3, unit_credits="4", credits=12)
    generation = _snapshot(
        "video_768p_long" if duration > 15 else "video_768p",
        unit="second",
        units=duration,
        unit_credits="2",
        credits=duration * 2,
    )
    return {
        "pipelineId": "pipeline-1",
        "authorizedAt": "2026-12-03T07:00:00+00:00",
        "walletOwnerId": "wallet-1",
        "durationSeconds": duration,
        "totalCredits": 8 + 12 + duration * 2,
        "analysisSnapshot": analysis,
        "firstFrameSnapshot": first_frame,
        "generationSnapshot": generation,
    }


def test_total_authorization_binds_pipeline_wallet_duration_and_three_caps() -> None:
    auth = load_total_authorization(
        _Conn(parent_user_id="wallet-1"),  # type: ignore[arg-type]
        detail={"totalAuthorization": _authorization()},
        pipeline_id="pipeline-1",
        actor_user_id="actor-1",
        expected_duration_seconds=16,
    )
    assert auth is not None
    assert auth["totalCredits"] == 52
    assert auth["firstFrameSnapshot"]["units"] == "3"
    assert auth["firstFrameSnapshot"]["quote_quantity"] == 1
    assert auth["generationSnapshot"]["quote_expires_at"] == 1


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda value: value.update(pipelineId="other"), "REPLICA_AUTHORIZATION_MISMATCH"),
        (lambda value: value.update(walletOwnerId="other"), "REPLICA_AUTHORIZATION_MISMATCH"),
        (lambda value: value.update(durationSeconds=15), "REPLICA_AUTHORIZATION_MISMATCH"),
        (lambda value: value.update(totalCredits=999), "REPLICA_AUTHORIZATION_INVALID"),
        (
            lambda value: value["firstFrameSnapshot"].update(credits=13),
            "REPLICA_AUTHORIZATION_INVALID",
        ),
        (
            lambda value: value["generationSnapshot"].update(quote_quantity=2),
            "REPLICA_AUTHORIZATION_INVALID",
        ),
    ],
)
def test_total_authorization_fails_closed_on_tampering(mutate, code: str) -> None:
    value = _authorization()
    mutate(value)
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        load_total_authorization(
            _Conn(parent_user_id="wallet-1"),  # type: ignore[arg-type]
            detail={"totalAuthorization": value},
            pipeline_id="pipeline-1",
            actor_user_id="actor-1",
            expected_duration_seconds=16,
        )
    assert excinfo.value.code == code


def test_authorized_generation_snapshot_does_not_reprice_or_apply_quote_ttl() -> None:
    snapshot = _authorization()["generationSnapshot"]
    validated = validate_authorized_pricing_snapshot(
        _Conn(parent_user_id="wallet-1"),  # type: ignore[arg-type]
        snapshot=snapshot,
        actor_user_id="actor-1",
        service="video_768p_long",
        units=Decimal(16),
    )
    assert validated["credits"] == 32
    assert validated["quote_expires_at"] == 1


def test_missing_authorization_key_is_the_only_legacy_path() -> None:
    assert (
        load_total_authorization(
            _Conn(parent_user_id="wallet-1"),  # type: ignore[arg-type]
            detail={},
            pipeline_id="pipeline-1",
            actor_user_id="actor-1",
        )
        is None
    )


def test_present_null_authorization_fails_closed_instead_of_using_current_price() -> None:
    with pytest.raises(rp.ReplicaPipelineError) as excinfo:
        load_total_authorization(
            _Conn(parent_user_id="wallet-1"),  # type: ignore[arg-type]
            detail={"totalAuthorization": None},
            pipeline_id="pipeline-1",
            actor_user_id="actor-1",
        )
    assert excinfo.value.code == "REPLICA_AUTHORIZATION_INVALID"
