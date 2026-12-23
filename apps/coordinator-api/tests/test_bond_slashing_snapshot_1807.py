"""#1807: bond_slashing binds a unique bond row and CAS-applies the slash."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from aitbc_shared import JobPayment
from eth_account import Account
from sqlmodel import select

from coordinator_api.contexts.infrastructure.domain import Job
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    apply_bond_slash_cas,
)
from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService, SlashingCondition
from coordinator_api.schemas import JobCreate, MinerRegister

PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"


def _miner(db_session, miner_id: str = "miner1", wallet: str = PROVIDER_WALLET):
    payload = MinerRegister(capabilities={}, concurrency=1, region=None, wallet_address=wallet)
    return MinerService(db_session).register(miner_id, payload)


def _bonded_job(db_session, *, bond_required: bool = True, state: str = "FAILED") -> Job:
    service = JobService(db_session)
    req = JobCreate(
        payload={"type": "inference", "prompt": "test"},
        constraints={"bond_required": bond_required, "min_bond_amount": "5"},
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
    job.state = state
    if state in {"FAILED", "COMPLETED", "RUNNING"}:
        job.completed_at = datetime.now(UTC)
    db_session.add(job)
    db_session.commit()
    db_session.refresh(job)
    return job


def _provider_bond(db_session, provider_id: str, amount: str = "10", bond_id: str = "bond-test") -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        bond_id=bond_id,
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        required_amount=Decimal("5"),
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


@pytest.fixture
def slash_env(monkeypatch):
    # #2976: pin the immediate path; the appeal window has its own suite.
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")


def _second_bond(db_session, provider_id: str, *, bond_id: str, amount: str) -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        bond_id=bond_id,
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        required_amount=Decimal("5"),
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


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
async def test_slash_updates_named_bond_when_provider_has_two_rows(db_session, slash_env):
    """With two active rows per provider_id, constraints.bond_id picks the target."""
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    job.constraints = {**(job.constraints or {}), "bond_id": "bond-target"}
    db_session.add(job)
    db_session.commit()

    untouched = _provider_bond(db_session, miner.id, amount="20", bond_id="bond-other")
    target = _provider_bond(db_session, miner.id, amount="10", bond_id="bond-target")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xbind"}

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

        # #5045: the submit targets the named bond's row — the write lands at
        # confirmation, on the TARGET row only.
        assert result["slashed"] is False
        rows = db_session.exec(select(PendingBondSlash)).all()
        assert [r.bond_id for r in rows] == ["bond-target"]
        counts = await _confirm_executing(db_session, client)
        assert counts["reconciled"] == 1

    db_session.refresh(untouched)
    db_session.refresh(target)
    assert untouched.amount == Decimal("20")
    assert target.amount == Decimal("7")


@pytest.mark.asyncio
async def test_slash_refuses_ambiguous_provider_without_bond_id(db_session, slash_env):
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    _provider_bond(db_session, miner.id, amount="10", bond_id="bond-a")
    _second_bond(db_session, miner.id, bond_id="bond-b", amount="12")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert result["reason"] == "no active bond"
    mock_client.assert_not_called()


def test_apply_bond_slash_cas_rejects_stale_amount(db_session):
    bond = _provider_bond(db_session, "miner-x", amount="10", bond_id="bond-cas")
    snapshot_amount = bond.amount
    snapshot_updated = bond.updated_at

    bond.amount = Decimal("12")
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)

    applied = apply_bond_slash_cas(
        db_session,
        bond.id,
        expected_amount=snapshot_amount,
        expected_updated_at=snapshot_updated,
        new_amount=Decimal("7"),
        status=ProviderBondStatus.ACTIVE,
        meta={**(bond.meta or {}), "slash_condition": "bad_result"},
    )
    assert applied is None
    row = db_session.get(ProviderBond, bond.id)
    assert row is not None and row.amount == Decimal("12")


@pytest.mark.asyncio
async def test_on_chain_slash_with_stale_snapshot_skips_blind_write(db_session, slash_env):
    """A concurrent top-up mid-flight must not produce a blind write.

    #5045 moved the write to confirmation time, where the bond is read
    FRESH — the detection-time snapshot the inline CAS raced against no
    longer exists. The pin inverts: instead of skipping the write, the
    confirmation must compute it against the topped-up amount (12 - 3 = 9),
    never the stale detection snapshot (10 - 3 = 7)."""
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    job.constraints = {**(job.constraints or {}), "bond_id": "bond-solo"}
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10", bond_id="bond-solo")

    def _post(url, json=None, **_kw):
        row = db_session.get(ProviderBond, bond.id)
        assert row is not None
        row.amount = Decimal("12")
        db_session.add(row)
        db_session.commit()
        return {"transaction_hash": "0xstale"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.side_effect = _post

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

        assert result["slashed"] is False  # in flight, not executed
        counts = await _confirm_executing(db_session, client)
        assert counts["reconciled"] == 1

    row = db_session.get(ProviderBond, bond.id)
    # slash amount 3 (30% of the detection-time 10) applied to the fresh 12
    assert row is not None and row.amount == Decimal("9")
    assert row.meta.get("slash_condition") == "bad_result"
