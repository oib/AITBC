"""#5046 pins — a bond in shortfall is still slashable for in-flight violations.

AUDIT-BOND-SLASH-SHORTFALL-SKIPPED-1: once a slash drops a bond below its
floor, a new violation on the same provider's other in-flight jobs finds
"no active bond" — `_bond_for_job` selects only ACTIVE and LOCKED bonds,
while the executor already accepts SHORTFALL. Funds are still in escrow,
yet the in-flight jobs carry no penalty.

The audit's repro, end to end: 10 AIT bond with a 10 AIT floor, two bonded
jobs. Fraud on job 1 → slashed, bond shortfall 5 AIT. Fraud on job 2 →
must slash (pre-fix: "no active bond").
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from aitbc_shared import JobPayment
from sqlmodel import select

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
)
from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    BondSlashingService,
    SlashingCondition,
)
from coordinator_api.contexts.payments.provider_binding import miner_wallet_address
from coordinator_api.schemas import JobCreate, MinerRegister

PROVIDER_WALLET = "0x" + "cd" * 20


@pytest.fixture(autouse=True)
def _chain_bond_listing(db_session, monkeypatch):
    """Mirror of the main harness: chain truth reflects the local projection."""

    def fake_list(self, provider_address: str) -> dict:
        provider_ids = {m.id for m in db_session.exec(select(Miner)).all() if miner_wallet_address(m) == provider_address}
        entries = [
            {
                "bond_id": bond.bond_id,
                "amount": int((bond.amount or Decimal("0")) * 10**18),
                "status": "active",
                "locked_until": None,
            }
            for bond in db_session.exec(select(ProviderBond)).all()
            if bond.provider_id in provider_ids
            and bond.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}
        ]
        return {"success": True, "provider": provider_address, "bonds": entries}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


@pytest.fixture
def slash_env(monkeypatch):
    # Mirror of the main harness fixture: a real keypair so the service can
    # validate key-controls-authority, and the window disabled so fraud
    # takes the immediate path.
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    from eth_account import Account

    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    return account


def _miner(db_session, miner_id: str = "miner1") -> Miner:
    payload = MinerRegister(capabilities={}, concurrency=1, region=None, wallet_address=PROVIDER_WALLET)
    return MinerService(db_session).register(miner_id, payload)


def _bonded_job(db_session) -> Job:
    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        constraints={"bond_required": True, "min_bond_amount": "5"},
        ttl_seconds=900,
        payment_amount=Decimal("5"),
        payment_currency="AITBC",
    )
    job = service.create_job(client_id="client1", req=req)
    payment = JobPayment(
        job_id=job.id,
        amount=Decimal("5"),
        currency="AITBC",
        payment_method="aitbc_token",
        status="escrowed",
        meta_data={},
    )
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(payment)
    job.payment_id = payment.id
    job.state = "FAILED"
    job.completed_at = datetime.now(UTC)
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job


def _provider_bond(db_session, provider_id: str, amount: str, required: str) -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        bond_id="bond-test",
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        required_amount=Decimal(required),
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


async def _confirm_executing(db_session, client) -> None:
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
    halved = {r.bond_id: r.pre_slash_amount_units // 2 for r in rows}

    def _burned_bond(self, bond_id):
        return {"success": True, "bond_id": bond_id, "amount": halved.get(bond_id, 0), "status": "active"}

    with patch.object(BlockchainService, "get_bond", _burned_bond):
        await BondSlashingService(db_session).execute_due_pending()


@pytest.mark.asyncio
async def test_audit_repro_shortfall_bond_slashes_second_inflight_job(db_session, slash_env):
    """ATTACK — the audit's repro end to end: 10 AIT bond, 10 AIT floor,
    fraud on job 1 slashes to shortfall 5 AIT; fraud on job 2 must still
    slash. Pre-fix the second slash answers 'no active bond' and the
    in-flight job carries no penalty although funds sit in escrow."""
    miner = _miner(db_session)
    bond = _provider_bond(db_session, miner.id, amount="10", required="10")
    job1 = _bonded_job(db_session)
    job1.assigned_miner_id = miner.id
    job2 = _bonded_job(db_session)
    job2.assigned_miner_id = miner.id
    db_session.add(job1)
    db_session.add(job2)
    db_session.commit()

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xslash1"}

        await BondSlashingService(db_session).slash(job1, SlashingCondition.FRAUD, "fraud on job 1")
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("5")  # fraud slashes 50% of 10
    assert bond.status == ProviderBondStatus.SHORTFALL.value  # 5 < required 10 — the audit's setup

    # Fraud on the second in-flight job: pre-fix this is where the audit's
    # 'no active bond' answer appears.
    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 1}
        client.post.return_value = {"transaction_hash": "0xslash2"}

        result = await BondSlashingService(db_session).slash(job2, SlashingCondition.FRAUD, "fraud on job 2")

        assert result.get("reason") != "no active bond", (
            "a shortfall bond still holds escrowed funds — the violation must slash"
        )
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount < Decimal("5"), "the second fraud must draw the bond down further"


@pytest.mark.asyncio
async def test_control_active_bond_still_slashes(db_session, slash_env):
    """CONTROL — the ordinary active-bond path is unchanged."""
    miner = _miner(db_session)
    bond = _provider_bond(db_session, miner.id, amount="10", required="5")
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xslash"}
        await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("5")
    assert bond.status == ProviderBondStatus.ACTIVE.value  # 5 >= required 5


@pytest.mark.asyncio
async def test_control_released_bond_still_not_selected(db_session, slash_env):
    """CONTROL — a bond in a genuinely terminal state (released back to the
    provider) must still answer no-bond: the fix widens the selection to
    SHORTFALL, not to everything."""
    miner = _miner(db_session)
    bond = _provider_bond(db_session, miner.id, amount="10", required="5")
    bond.status = ProviderBondStatus.RELEASED.value
    db_session.add(bond)
    db_session.commit()
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")
    assert result["slashed"] is False
    assert result.get("reason") == "no active bond"


@pytest.mark.asyncio
async def test_control_active_plus_shortfall_does_not_evade(db_session, slash_env):
    """CONTROL — a provider carrying one active bond AND a leftover shortfall
    row must still be slashed: a naive widening of the selection would hit
    the multi-row ambiguity guard and let the violation escape entirely,
    which is a worse hole than the one this row fixes. The selection tiers
    active/locked ahead of shortfall."""
    miner = _miner(db_session)
    active = _provider_bond(db_session, miner.id, amount="10", required="5")
    leftover = ProviderBond(
        provider_id=miner.id,
        bond_id="bond-old",
        status=ProviderBondStatus.SHORTFALL.value,
        amount=Decimal("3"),
        required_amount=Decimal("10"),
    )
    db_session.add(leftover)
    db_session.commit()
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xslash"}
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")
        assert result.get("reason") != "no active bond", (
            "the presence of a dead shortfall row must not shield the active bond from slashing"
        )
        await _confirm_executing(db_session, client)

    db_session.refresh(active)
    assert active.amount == Decimal("5"), "the active bond is the tier-preferred candidate"
    db_session.refresh(leftover)
    assert leftover.amount == Decimal("3"), "the shortfall row is untouched while the active bond answers"


@pytest.mark.asyncio
async def test_lone_shortfall_bond_is_selected(db_session, slash_env):
    """The direct unit shape of the audit fix: a provider whose ONLY row is
    in shortfall — the in-flight violation binds it and slashes."""
    miner = _miner(db_session)
    bond = _provider_bond(db_session, miner.id, amount="5", required="10")
    bond.status = ProviderBondStatus.SHORTFALL.value
    db_session.add(bond)
    db_session.commit()
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xslash"}
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")
        assert result.get("reason") != "no active bond"
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount < Decimal("5"), "the shortfall bond is drawn down by the second violation"
