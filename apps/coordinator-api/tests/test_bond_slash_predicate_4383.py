"""#4383: slash/sweep/adjudication must use dispatch's bond predicate.

Dispatch forces a bond three ways — the client constraint flag,
``COORDINATOR_BOND_REQUIRE``, and the payment-amount threshold — but the
slash paths only read ``constraints["bond_required"]``, which nothing
server-side stamps. A threshold-forced fraud job was therefore
dispatch-checked but un-slashable. These pins hold the shared predicate
``bond_required_for_job`` and the ``BondSlashingService.slash`` gate to
the dispatch decision.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from eth_account import Account
from sqlmodel import select

from aitbc_shared import JobPayment

from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import (
    JobService,
    bond_required_for_job,
)
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    BondSlashingService,
    SlashingCondition,
    _job_bond_required,
)
from coordinator_api.schemas import JobCreate, MinerRegister

PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"


@pytest.fixture
def slash_env(monkeypatch):
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")


def _miner(db_session, miner_id: str = "miner1") -> Miner:
    payload = MinerRegister(capabilities={}, concurrency=1, region=None, wallet_address=PROVIDER_WALLET)
    return MinerService(db_session).register(miner_id, payload)


def _job(
    db_session,
    *,
    payment_amount: str,
    constraints: dict | None = None,
    state: str = "FAILED",
) -> Job:
    """Job whose bond requirement comes only from the payment threshold."""
    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        constraints=constraints if constraints is not None else {"min_bond_amount": "5"},
        ttl_seconds=900,
        payment_amount=Decimal(payment_amount),
        payment_currency="AITBC",
    )
    job = service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal(payment_amount),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data={},
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.payment_id = payment.id
    job.state = state
    job.completed_at = datetime.now(UTC)
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job


def _provider_bond(db_session, provider_id: str, amount: str = "10") -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        bond_id="bond-4383",
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        required_amount=Decimal("5"),
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


def test_threshold_forced_job_requires_bond(db_session):
    """payment_amount >= COORDINATOR_BOND_HIGH_VALUE_THRESHOLD (default 10)
    forces a bond at dispatch even with no constraint flag."""
    job = _job(db_session, payment_amount="50")
    # create_job serializes the full constraint record — the flag is present
    # but False, which is exactly what the old flag-only slash check read.
    assert not (job.constraints or {}).get("bond_required")
    assert bond_required_for_job(db_session, job)
    assert _job_bond_required(db_session, job)


def test_small_unflagged_job_does_not_require_bond(db_session):
    """Guard against over-correction: below threshold and unflagged stays free."""
    job = _job(db_session, payment_amount="5")
    assert not bond_required_for_job(db_session, job)
    assert not _job_bond_required(db_session, job)


def test_explicit_constraint_flag_still_requires_bond(db_session):
    job = _job(db_session, payment_amount="1", constraints={"bond_required": True})
    assert bond_required_for_job(db_session, job)


def test_payment_row_amount_drives_threshold(db_session):
    """The persisted JobPayment.amount is authoritative at dispatch; the
    slash-side lookup must see it even if job.payment_amount disagrees."""
    job = _job(db_session, payment_amount="1")
    payment = db_session.exec(select(JobPayment).where(JobPayment.job_id == job.id)).one()
    payment.amount = Decimal("50")
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(job)
    assert bond_required_for_job(db_session, job)


async def _confirm_executing(db_session, client) -> dict[str, int]:
    """#5045: a submit only puts the slash in flight — EXECUTED plus the bond
    write arrive when the confirmation pass sees the tx sealed with effect."""
    rows = [r for r in db_session.exec(select(PendingBondSlash)).all() if r.status == PendingBondSlashStatus.EXECUTING.value]
    assert rows, "no executing slash rows to confirm"
    client.get_json.return_value = [
        {
            "tx_hash": r.submitted_tx_hash,
            "type": "BOND_SLASH",
            "status": "confirmed",
            "block_height": 100,
            "payload": {"bond_id": r.bond_id, "pending_id": r.id, "amount": 1},
        }
        for r in rows
    ]
    # #5139: sealing alone no longer settles the row — the chain bond must
    # show the burn. Halve each row's pre-slash snapshot so the amount-drop
    # evidence arm fires for every executing row.
    halved = {r.bond_id: r.pre_slash_amount_units // 2 for r in rows}

    def _burned_bond(self, bond_id):
        return {
            "success": True,
            "bond_id": bond_id,
            "amount": halved.get(bond_id, 0),
            "status": "active",
        }

    with patch.object(BlockchainService, "get_bond", _burned_bond):
        return await BondSlashingService(db_session).execute_due_pending()


@pytest.mark.asyncio
async def test_threshold_forced_fraud_is_slashable(db_session, slash_env):
    """Decisive pin: a threshold-forced job with no constraint flag must
    pass the slash() gate — pre-fix it returned 'job does not require a
    bond' and the fraud went unpunished."""
    miner = _miner(db_session)
    job = _job(db_session, payment_amount="50")
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xfraud"}

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")

        # #5045: the gate passing means the tx is submitted — the burn books
        # when the confirmation pass sees it sealed.
        assert result["slashed"] is False
        assert "submitted" in result["reason"]
        db_session.refresh(bond)
        assert bond.amount == Decimal("10")
        counts = await _confirm_executing(db_session, client)
        assert counts["reconciled"] == 1

    rows = db_session.exec(select(PendingBondSlash)).all()
    assert rows[0].submitted_tx_hash == "0xfraud"
    assert rows[0].status == PendingBondSlashStatus.EXECUTED.value
    db_session.refresh(bond)
    assert bond.amount == Decimal("5")  # 50% FRAUD rate on 10


@pytest.mark.asyncio
async def test_unflagged_small_job_still_not_slashable(db_session, slash_env):
    """Guard: the gate must still refuse jobs no predicate forces."""
    miner = _miner(db_session)
    job = _job(db_session, payment_amount="5")
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id, amount="10")

    result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")
    assert result == {"slashed": False, "reason": "job does not require a bond"}
