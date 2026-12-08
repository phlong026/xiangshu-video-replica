from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.account_diagnosis_contract import DiagnosisEvidence, DiagnosisFinding, DiagnosisReportV2


def _evidence() -> DiagnosisEvidence:
    return DiagnosisEvidence.model_validate(
        {
            "evidenceId": "frame-a",
            "platform": "douyin",
            "canonicalAccountId": "example-account",
            "canonicalVideoId": "example-video",
            "source": "media",
            "capturedAt": "2026-12-08T00:00:00Z",
            "timeMs": 0,
        }
    )


def test_v2_round_trip_keeps_data_level_separate_from_completeness() -> None:
    report = DiagnosisReportV2(
        dataLevel="L2",
        completeness="partial",
        missingReasons=["BENCHMARK_UNAVAILABLE"],
        findings=[DiagnosisFinding(text="首帧有标题", kind="observed", evidenceRefs=["frame-a"])],
        evidence=[_evidence()],
    )
    reloaded = DiagnosisReportV2.model_validate_json(report.model_dump_json())
    assert reloaded == report
    assert reloaded.schemaVersion == 2
    assert reloaded.evidence[0].timeMs == 0


def test_v2_rejects_unbound_or_ambiguous_facts() -> None:
    with pytest.raises(ValidationError, match="事实观察必须提供证据"):
        DiagnosisFinding(text="事实", kind="observed")
    finding = DiagnosisFinding(text="事实", kind="observed", evidenceRefs=["frame-b"])
    with pytest.raises(ValidationError, match="只能引用本报告"):
        DiagnosisReportV2(
            dataLevel="L1", completeness="complete", findings=[finding], evidence=[_evidence()]
        )
    with pytest.raises(ValidationError, match="证据编号不能重复"):
        DiagnosisReportV2(
            dataLevel="L1", completeness="complete", evidence=[_evidence(), _evidence()]
        )


@pytest.mark.parametrize(
    "patch",
    [{"timeMs": -1}, {"timeMs": "0"}, {"canonicalVideoId": None}, {"source": "public"}],
)
def test_v2_rejects_invalid_frame_metadata(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DiagnosisEvidence.model_validate({**_evidence().model_dump(), **patch})


def test_v2_requires_missing_reason_for_partial_report() -> None:
    with pytest.raises(ValidationError, match="须说明缺项"):
        DiagnosisReportV2(dataLevel="L1", completeness="basic_only")


@pytest.mark.parametrize("succeeded", [True, False])
def test_async_billing_uses_original_payer_after_reassignment(monkeypatch, succeeded):
    import json
    from unittest.mock import Mock

    from app import usage_billing as billing

    snapshot = {
        "service": "account_diagnosis",
        "unit": billing.SERVICES["account_diagnosis"].unit,
        "enabled": True,
        "unit_credits": "20",
        "unit_rounding": "exact",
        "discount_basis_points": 10_000,
        "consumption_rounding": "ceil",
        "points_per_yuan": "100",
        "reserved_wallet_owner_id": "untrusted-input",
    }
    operation = {}
    main = Mock()
    main.api_key_id = None
    main.auth_source = "session"
    amounts = {"wallet-a": [100, 0], "wallet-b": [55, 45]}
    parent = ["wallet-a"]

    def execute(sql, args=()):
        result = Mock()
        result.rowcount = 1
        if "pg_advisory" in sql:
            pass
        elif sql.startswith("SELECT id, budget_units"):
            result.fetchone.return_value = operation or None
        elif sql.startswith("SELECT parent_user_id"):
            result.fetchone.return_value = (parent[0],)
        elif sql.startswith("SELECT available_credits"):
            result.fetchone.return_value = (amounts[args[0]][0],)
        elif "available_credits=available_credits-%s" in sql:
            available, reserved, owner, _ = args
            amounts[owner][0] -= available
            amounts[owner][1] += reserved
        elif sql.startswith("SELECT id,credits,remaining_credits"):
            result.fetchall.return_value = []
        elif sql.startswith("INSERT INTO billing_operations"):
            operation.update(
                id=args[0],
                user_id=args[1],
                billing_round=args[5],
                pricing_snapshot_json=args[9],
                budget_units=args[11],
                reserved_credits=args[12],
                funding_json=args[13],
                request_fingerprint=args[14],
                state="PENDING",
            )
        elif sql.startswith("SELECT * FROM billing_operations"):
            result.fetchone.return_value = operation
        elif sql.startswith("SELECT user_id FROM wallets"):
            assert args == ("wallet-a",)
        elif "available_credits=available_credits+%s" in sql:
            refund, reserved, owner, _ = args
            amounts[owner][0] += refund
            amounts[owner][1] -= reserved
        elif sql.startswith("UPDATE billing_operations SET state="):
            operation.update(state=args[0], actual_units=args[1], charged_credits=args[2])
        else:
            pytest.fail(f"Unexpected SQL: {sql}")
        return result

    main.execute.side_effect = execute
    monkeypatch.setattr(billing, "enforce_sub_account_feature", Mock())
    monkeypatch.setattr(billing, "enforce_sub_account_quota", Mock())
    ledger = Mock()
    monkeypatch.setattr(billing, "_ledger", ledger)
    args = dict(
        user_id="employee",
        service="account_diagnosis",
        source_id="example-task",
        units=1,
        pricing_snapshot=snapshot,
        pin_wallet_owner=True,
    )
    first = billing.accept_operation(main, **args)
    assert json.loads(operation["pricing_snapshot_json"])["reserved_wallet_owner_id"] == "wallet-a"
    assert snapshot["reserved_wallet_owner_id"] == "untrusted-input"
    assert amounts == {"wallet-a": [80, 20], "wallet-b": [55, 45]}
    parent[0] = "wallet-b"
    assert billing.accept_operation(main, **args) == first
    recorded = operation["pricing_snapshot_json"]
    operation["pricing_snapshot_json"] = json.dumps(snapshot | {"reserved_wallet_owner_id": None})
    outcome = dict(
        operation_id=first,
        units=1,
        succeeded=succeeded,
        cancelled=not succeeded,
        require_pinned_wallet_owner=True,
    )
    with pytest.raises(RuntimeError, match="缺少有效原付款账户"):
        billing.finish_operation(main, **outcome)
    assert amounts == {"wallet-a": [80, 20], "wallet-b": [55, 45]}
    operation["pricing_snapshot_json"] = recorded
    charged = 20 if succeeded else 0
    assert billing.finish_operation(main, **outcome) == charged
    assert billing.finish_operation(main, **outcome) == charged
    assert amounts == {"wallet-a": [100 - charged, 0], "wallet-b": [55, 45]}
    assert [call.args[2:5] for call in ledger.call_args_list] == [
        ("wallet-a", 1, "RESERVE"),
        ("wallet-a", 1, "SETTLE" if succeeded else "RELEASE"),
    ]
