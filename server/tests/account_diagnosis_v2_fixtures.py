"""AC-26 用真实客户会话、共享钱包和 PostgreSQL 核对拒绝路径的副作用。"""

from dataclasses import dataclass

import psycopg
import pytest
from test_customer_center import account
from test_sub_account_permissions import _create_sub, _set_permissions, _sub_session

from app.account_diagnosis_entitlement import claim_free_quota, wallet_owner
from app.customer_sub_account_routes import router as sub_account_router
from app.db_portable import BusinessConnection

V1_REPORT_ID = "diagnosis-v1-history"


@dataclass(frozen=True)
class DiagnosisPrincipals:
    wallet_owner_id: str
    master_headers: dict[str, str]
    sub_id: str
    sub_headers: dict[str, str]
    outsider_headers: dict[str, str]

    def set_sub_scope(self, client, businesses: list[str]) -> None:
        response = _set_permissions(client, self.master_headers, self.sub_id, businesses=businesses)
        assert response.status_code == 200, response.text


@pytest.fixture
def diagnosis_principals(registration_client, route_state: str) -> DiagnosisPrincipals:
    from test_account_diagnosis_pg import _seed_package_order, _seed_tariff, _seed_wallet

    client = registration_client
    client.app.include_router(sub_account_router)
    master_headers, owner_id = account(client, "diagnosis_v2_owner")
    outsider_headers, _ = account(client, "diagnosis_v2_outside")
    created = _create_sub(
        client,
        master_headers,
        username="diagnosis_v2_sub",
        permissions={
            "businesses": ["viral_data"],
            "allow_api_keys": True,
            "allow_publish_accounts": True,
        },
    )
    assert created.status_code == 201, created.text
    sub_headers, sub = _sub_session(client, "diagnosis_v2_sub")
    with psycopg.connect(route_state) as raw:
        conn = BusinessConnection.postgres(raw)
        assert wallet_owner(conn, sub["user_id"]) == owner_id
        _seed_tariff(raw)
        _seed_package_order(raw, owner_id)
        _seed_wallet(raw, owner_id, 100)
        raw.execute(
            "INSERT INTO account_diagnosis_reports "
            "(id,user_id,wallet_owner_id,input_url,status,report_json) "
            """VALUES (%s,%s,%s,'historic-target','SUCCEEDED','{"score":64}')""",
            (V1_REPORT_ID, owner_id, owner_id),
        )
        assert claim_free_quota(conn, owner_id=owner_id, device_id=None, report_id=V1_REPORT_ID)
    return DiagnosisPrincipals(
        owner_id, master_headers, sub["user_id"], sub_headers, outsider_headers
    )


@dataclass(frozen=True)
class DiagnosisEffects:
    wallet: tuple
    free_grants: list[tuple]
    jobs: list[tuple]
    snapshots: list[tuple]
    operations: list[tuple]
    ledger: list[tuple]


def diagnosis_effects(dsn: str, owner_id: str) -> DiagnosisEffects:
    with psycopg.connect(dsn) as raw:
        wallet = raw.execute(
            "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (owner_id,)
        ).fetchone()
        assert wallet is not None
        return DiagnosisEffects(
            wallet=wallet,
            free_grants=raw.execute(
                "SELECT report_id FROM account_diagnosis_free_grants WHERE user_id=%s",
                (owner_id,),
            ).fetchall(),
            jobs=raw.execute(
                "SELECT id,status,report_snapshot_id,billed_credits FROM account_diagnosis_jobs "
                "WHERE wallet_owner_id=%s ORDER BY created_at,id",
                (owner_id,),
            ).fetchall(),
            snapshots=raw.execute(
                "SELECT r.id,r.source_task_id,r.version FROM account_diagnosis_job_reports r "
                "JOIN account_diagnosis_jobs j ON j.id=r.source_task_id WHERE j.wallet_owner_id=%s "
                "ORDER BY r.source_task_id,r.version",
                (owner_id,),
            ).fetchall(),
            operations=raw.execute(
                "SELECT id,state,charged_credits FROM billing_operations "
                "WHERE service='account_diagnosis' ORDER BY id"
            ).fetchall(),
            ledger=raw.execute(
                "SELECT t.type,t.available_delta,t.reserved_delta FROM wallet_transactions t "
                "JOIN billing_operations b ON b.id=t.billing_operation_id "
                "WHERE b.service='account_diagnosis' AND t.user_id=%s ORDER BY t.created_at,t.id",
                (owner_id,),
            ).fetchall(),
        )
