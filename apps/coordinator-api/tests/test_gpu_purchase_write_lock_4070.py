"""#4070: GPU purchase must not hold the request session's write txn across
the second-session payment write.

The prepared-job branch of ``_open_purchase_job`` leaves ``booking`` dirty on
the request session. The agent-binding resolves inside ``_create_purchase_payment``
then autoflush it — opening a sqlite write txn the session keeps until the
post-payment commit. ``PaymentService.create_payment`` runs on a second
session, sqlite allows one writer, and its pending-row ``INSERT INTO
job_payments`` commit hit ``database is locked`` → every agent-bound
prepared-job purchase ended ``402 Payment failed: failed``.

Every existing purchase test monkeypatches ``create_payment`` outright, so
the second-session write was never exercised. This test runs the real
``create_payment`` and stubs only the chain-facing ``_route_escrow``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from aitbc.auth import create_access_token
from aitbc_shared import JobPayment

from coordinator_api.contexts.agent_identity.domain.agent_identity import (
    AgentIdentity,
    ChainType,
    CrossChainMapping,
)
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.infrastructure.domain.user import User, Wallet
from coordinator_api.contexts.payments.services.payments import PaymentService

BUYER = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER_AGENT = "gpu-buyer-agent-4070"
PROVIDER_AGENT = "gpu-provider-agent-4070"
JOB_ID = "job-purchase-4070"


@pytest.fixture
def client_token() -> str:
    return create_access_token("client1", "client")


@pytest.fixture
def miner_token() -> str:
    return create_access_token("gpu_miner_4070", "miner")


@pytest.fixture
def gpu_id(client, miner_token) -> str:
    resp = client.post(
        "/v1/market/gpu/register",
        headers={"Authorization": f"Bearer {miner_token}"},
        json={
            "gpu": {
                "name": "NVIDIA GeForce RTX 4060 Ti",
                "memory_gb": 16,
                "compute_capability": "8.9",
                "price_per_hour": "0.05",
                "resource_id": "node2-rtx4060ti-4070",
            }
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["gpu_id"])


def _seed_buyer_job_and_agents(db_session) -> None:
    """Seed the buyer user/wallet, agent mappings and the prepared job."""
    now = datetime.now(UTC)
    if db_session.get(User, "client1") is None:
        db_session.add(User(id="client1", email="client1@example.com", username="client1"))
    if not db_session.exec(select(Wallet).where(Wallet.user_id == "client1")).first():
        db_session.add(Wallet(user_id="client1", address=BUYER.lower()))
    for agent_id, address in ((BUYER_AGENT, BUYER), (PROVIDER_AGENT, PROVIDER)):
        db_session.add(AgentIdentity(agent_id=agent_id, owner_address=address.lower()))
        db_session.add(
            CrossChainMapping(agent_id=agent_id, chain_id=1, chain_type=ChainType.ETHEREUM, chain_address=address.lower())
        )
    db_session.add(
        Job(
            id=JOB_ID,
            client_id="client1",
            client_ref="client1",
            state="QUEUED",
            payload={"type": "gpu_compute"},
            constraints={},
            ttl_seconds=3600,
            requested_at=now,
            expires_at=now + timedelta(hours=1),
        )
    )
    db_session.commit()


@pytest.mark.unit
def test_prepared_job_purchase_with_agent_binding_survives_sqlite(client, client_token, db_session, gpu_id, monkeypatch):
    """Real create_payment on its own session must not hit 'database is locked'."""
    _seed_buyer_job_and_agents(db_session)

    # Only the chain-facing escrow leg is stubbed — the pending-row commit
    # that used to hit SQLITE_BUSY runs for real on payment_session.
    async def fake_route_escrow(self, payment, payment_data, quote):
        payment.status = "escrowed"

    monkeypatch.setattr(PaymentService, "_route_escrow", fake_route_escrow)

    buy_resp = client.post(
        "/v1/market/gpu/purchase",
        headers={"Authorization": f"Bearer {client_token}"},
        json={
            "buyer_id": "client1",
            "gpu_id": gpu_id,
            "duration_hours": 0.05,
            "payment_method": "blockchain",
            "job_id": JOB_ID,
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "buyer_agent_id": BUYER_AGENT,
            "provider_agent_id": PROVIDER_AGENT,
            "buyer_lock_signature": "0xdeadbeef",
            "buyer_lock_nonce": 1,
        },
    )
    assert buy_resp.status_code == 200, buy_resp.text
    assert buy_resp.json()["status"] == "purchased"
    assert buy_resp.json()["payment_status"] == "escrowed"

    payment = db_session.exec(select(JobPayment).where(JobPayment.job_id == JOB_ID)).first()
    assert payment is not None
    assert payment.status == "escrowed"
