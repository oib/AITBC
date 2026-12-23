"""Tests for automatic provider-bond slashing (G5).

A bond is on-chain, but until now it could only be slashed by a manual admin call.
This suite checks the coordinator-driven automatic slash for downtime, fraud, and
bad-result conditions.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from aitbc_shared import JobPayment
from eth_account import Account
from fastapi import HTTPException

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.infrastructure.domain import Job, Miner
from coordinator_api.contexts.infrastructure.services.jobs import JobService
from coordinator_api.contexts.infrastructure.services.miners import MinerService
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    is_provider_eligible,
    set_provider_bond_status,
)
from coordinator_api.contexts.payments.provider_binding import miner_wallet_address
from sqlmodel import select
from coordinator_api.contexts.market.services.bond_slash_sweeper import BondSlashSweeper
from coordinator_api.contexts.market.domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
)
from coordinator_api.contexts.market.services.bond_slashing import (
    SlashingCondition,
    BondSlashingService,
    _job_bond_required,
    _compute_slash_amount,
)
from coordinator_api.schemas import JobCreate, MinerRegister


PROVIDER_WALLET = "0x1111111111111111111111111111111111111111"
UNITS_PER_AIT = 36_000_000


@pytest.fixture(autouse=True)
def _chain_bond_listing(db_session, monkeypatch):
    """#1926: dispatch eligibility re-verifies ProviderBond against chain.
    Mirror the local projection as chain truth so these tests keep
    exercising the bond-floor logic rather than the RPC stub."""

    def fake_list(self, provider_address: str) -> dict:
        provider_ids = {m.id for m in db_session.exec(select(Miner)).all() if miner_wallet_address(m) == provider_address}
        entries = [
            {
                "bond_id": bond.bond_id,
                "amount": int((bond.amount or Decimal("0")) * UNITS_PER_AIT),
                "status": "active",
                "locked_until": None,
            }
            for bond in db_session.exec(select(ProviderBond)).all()
            if bond.provider_id in provider_ids
            and bond.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}
        ]
        return {"success": True, "provider": provider_address, "bonds": entries}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


def _miner(db_session, miner_id: str = "miner1", wallet: str = PROVIDER_WALLET) -> Miner:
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


def test_job_bond_required_reads_constraints(db_session):
    job = Job(constraints={"bond_required": True})
    assert _job_bond_required(db_session, job)
    job = Job(constraints={"bond_required": False})
    assert not _job_bond_required(db_session, job)
    job = Job(constraints=None)
    assert not _job_bond_required(db_session, job)


def test_slash_amount_computed_deterministically():
    # #5047: amounts are compute-units (1 AIT = 36,000,000) — a 10% slash of a
    # 1 AIT bond is 3.6M units (0.1 AIT), not the whole bond.
    bond = ProviderBond(amount=Decimal("10"))
    assert _compute_slash_amount(bond, SlashingCondition.DOWNTIME) == 36_000_000  # 10% = 1 AIT
    assert _compute_slash_amount(bond, SlashingCondition.BAD_RESULT) == 108_000_000  # 30% = 3 AIT
    assert _compute_slash_amount(bond, SlashingCondition.FRAUD) == 180_000_000  # 50% = 5 AIT

    bond = ProviderBond(amount=Decimal("1"))
    assert _compute_slash_amount(bond, SlashingCondition.DOWNTIME) == 3_600_000  # 0.1 AIT


@pytest.fixture
def slash_env(monkeypatch):
    # Use a real keypair so the service can validate that the private key
    # actually controls the configured authority. #2976: these tests pin the
    # immediate-execution path — the appeal window is covered in
    # test_pending_bond_slash_window.py.
    monkeypatch.setenv("BOND_SLASH_WINDOW_ENABLED", "false")
    account = Account.create()
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", account.address)
    monkeypatch.setenv("BOND_SLASH_PRIVATE_KEY", account.key.hex())
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")


async def _confirm_executing(db_session, client) -> None:
    """#5045: a submit only puts the slash in flight — EXECUTED plus the bond
    write arrive when the confirmation pass sees the tx sealed with effect.
    Drive that pass for every executing row by putting its own tagged
    BOND_SLASH, confirmed at a height, into the authority scan."""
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
        await BondSlashingService(db_session).execute_due_pending()


@pytest.mark.asyncio
async def test_slash_happens_for_bonded_bad_result(db_session, slash_env):
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 5}
        client.post.return_value = {"transaction_hash": "0xdeadbeef"}

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad output")

        # #5045: submit is not execution — the bond write lands when the
        # confirmation pass sees the tx sealed with effect.
        assert result["slashed"] is False
        db_session.refresh(bond)
        assert bond.amount == Decimal("10")
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("7")
    assert bond.status == ProviderBondStatus.ACTIVE.value  # 7 >= required 5
    assert bond.meta["slash_condition"] == "bad_result"
    assert bond.meta["slash_tx_hash"] == "0xdeadbeef"


@pytest.mark.asyncio
async def test_slash_marks_shortfall_when_remaining_below_required(db_session, slash_env):
    """A partial slash that leaves the bond below the required amount is a shortfall."""
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="6")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xshortfall"}

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad output")

        assert result["slashed"] is False  # #5045: in flight, not executed
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("4.2")  # #5047: exactly 30% of 6 = 1.8 slashed in units
    assert bond.status == ProviderBondStatus.SHORTFALL.value  # 4.2 < required 5


@pytest.mark.asyncio
async def test_slash_liquidates_bond_when_full(db_session, slash_env):
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="1")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 0}
        client.post.return_value = {"transaction_hash": "0xliquidated"}

        result = await BondSlashingService(db_session).slash(job, SlashingCondition.FRAUD, "fraud")

        assert result["slashed"] is False  # #5045: in flight, not executed
        # #5047: a percentage slash of a positive balance never zeroes it on
        # its own — liquidation arrives when the stored slash was computed
        # against a larger balance than the bond holds at confirmation (a
        # sibling slash drained it in between), so the units cap binds to the
        # full remainder.
        db_session.refresh(bond)
        bond.amount = Decimal("0.4")
        db_session.commit()
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("0")
    assert bond.status == ProviderBondStatus.LIQUIDATED.value


@pytest.mark.asyncio
async def test_slash_skips_without_bond(db_session, slash_env):
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")
    assert result["slashed"] is False
    assert result["reason"] == "no active bond"
    mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_slash_skips_mismatched_private_key(db_session, monkeypatch):
    """A private key that does not match the authority address disables slashing."""
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", "0x2222222222222222222222222222222222222222")
    monkeypatch.setenv(
        "BOND_SLASH_PRIVATE_KEY",
        "0x1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
    )
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id)

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")
    assert result["slashed"] is False
    assert result["reason"] == "slashing not configured"
    mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_slash_skips_unconfigured(db_session):
    for var in ("BOND_SLASH_AUTHORITY_ADDRESS", "BOND_SLASH_PRIVATE_KEY", "BOND_BURN_ADDRESS"):
        os.environ.pop(var, None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id)

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")
    assert result["slashed"] is False
    assert result["reason"] == "slashing not configured"
    mock_client.assert_not_called()


@contextmanager
def _non_closing_session(session):
    yield session


@pytest.mark.asyncio
async def test_sweeper_finds_stale_running_job(db_session, slash_env):
    miner = _miner(db_session)
    miner.last_heartbeat = datetime.now(UTC) - timedelta(seconds=600)
    db_session.add(miner)
    job = _bonded_job(db_session, state="RUNNING")
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id, amount="10")

    sweeper = BondSlashSweeper(
        interval_seconds=1,
        batch_size=10,
        session_factory=lambda: _non_closing_session(db_session),
    )

    with patch("coordinator_api.contexts.market.services.bond_slash_sweeper.BondSlashingService") as mock_svc:
        instance = mock_svc.return_value
        instance.slash = AsyncMock(return_value={"slashed": True, "amount": 1})
        counts = await sweeper.run_once()
        assert counts["stale"] == 1
        assert counts["slashed"] == 1
        instance.slash.assert_awaited_once()
        _, args, _ = instance.slash.mock_calls[0]
        assert args[1] == SlashingCondition.DOWNTIME


# ---------------------------------------------------------------------------
# D1: only an operator's ruling slashes. A rejection is a claim, not a finding.
# ---------------------------------------------------------------------------


def _disputable_job(db_session, miner):
    """A bonded job whose escrow is sitting in the customer's acceptance window."""
    job = _bonded_job(db_session, state="COMPLETED")
    job.assigned_miner_id = miner.id
    job.payment_status = "pending_acceptance"
    payment = db_session.get(JobPayment, job.payment_id)
    payment.status = "pending_acceptance"
    payment.meta_data = {"acceptance_deadline": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    db_session.add(job)
    db_session.add(payment)
    db_session.commit()
    db_session.refresh(job)
    return job


@pytest.mark.asyncio
async def test_customer_rejection_does_not_slash_the_bond(db_session, slash_env):
    """Rejecting opens a dispute and leaves the bond alone (D1).

    Slashing here would let a buyer burn half a provider's stake by typing a reason,
    with no operator in the loop -- the mirror of the unilateral release the
    acceptance window was built to remove.
    """
    from coordinator_api.contexts.infrastructure.routers.client import reject_job
    from coordinator_api.schemas import JobRejection

    miner = _miner(db_session)
    job = _disputable_job(db_session, miner)
    bond = _provider_bond(db_session, miner.id, amount="10")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        view = await reject_job(
            request=None,
            job_id=job.id,
            req=JobRejection(reason="the transcript is empty"),
            session=db_session,
            user={"sub": "client1"},
        )

    assert view.payment_status == "disputed"
    mock_client.assert_not_called()
    db_session.refresh(bond)
    assert bond.amount == Decimal("10")
    assert bond.status == ProviderBondStatus.ACTIVE.value


# ---------------------------------------------------------------------------
# Bond-floor enforcement (G3 follow-up)
# ---------------------------------------------------------------------------


def test_is_provider_eligible_requires_active_or_locked_status(db_session):
    assert is_provider_eligible(db_session, "unknown") is False
    _provider_bond(db_session, "miner1", amount="10")
    assert is_provider_eligible(db_session, "miner1") is True

    bond = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "miner1")).first()
    bond.status = ProviderBondStatus.SHORTFALL.value
    db_session.add(bond)
    db_session.commit()
    assert is_provider_eligible(db_session, "miner1") is False


def test_is_provider_eligible_checks_amount_against_min_amount(db_session):
    _provider_bond(db_session, "miner1", amount="10")
    assert is_provider_eligible(db_session, "miner1", min_amount=Decimal("5")) is True
    assert is_provider_eligible(db_session, "miner1", min_amount=Decimal("15")) is False


def test_is_provider_eligible_uses_required_amount_as_floor(db_session):
    bond = _provider_bond(db_session, "miner1", amount="3")
    bond.required_amount = Decimal("5")
    db_session.add(bond)
    db_session.commit()
    assert is_provider_eligible(db_session, "miner1") is False

    bond.amount = Decimal("6")
    db_session.add(bond)
    db_session.commit()
    assert is_provider_eligible(db_session, "miner1") is True


def test_set_provider_bond_status_preserves_amount_and_required_amount(db_session):
    _provider_bond(db_session, "miner1", amount="10")
    set_provider_bond_status(db_session, "miner1", ProviderBondStatus.LOCKED)
    bond = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "miner1")).first()
    assert bond.status == ProviderBondStatus.LOCKED.value
    assert bond.amount == Decimal("10")
    assert bond.required_amount == Decimal("5")


def test_job_service_filters_providers_below_bond_floor(db_session, monkeypatch):
    monkeypatch.setenv("COORDINATOR_BOND_MIN_AMOUNT", "5")
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    bond = _provider_bond(db_session, miner.id, amount="2")
    assert JobService(db_session)._satisfies_constraints(job, miner) is False

    bond.amount = Decimal("10")
    db_session.add(bond)
    db_session.commit()
    assert JobService(db_session)._satisfies_constraints(job, miner) is True


def test_job_service_uses_constraints_min_bond_amount(db_session, monkeypatch):
    monkeypatch.setenv("COORDINATOR_BOND_MIN_AMOUNT", "1")
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.constraints = {"bond_required": True, "min_bond_amount": "15"}
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")
    assert JobService(db_session)._satisfies_constraints(job, miner) is False

    bond.amount = Decimal("20")
    db_session.add(bond)
    db_session.commit()
    assert JobService(db_session)._satisfies_constraints(job, miner) is True


@pytest.mark.asyncio
async def test_operator_ruling_for_refund_slashes_the_bond(db_session, slash_env):
    """The refund branch of the admin ruling is where the fraud slash lives."""
    from coordinator_api.contexts.infrastructure.routers.admin import resolve_dispute
    from coordinator_api.schemas import DisputeResolution

    miner = _miner(db_session)
    job = _disputable_job(db_session, miner)
    job.payment_status = "disputed"
    db_session.add(job)
    db_session.commit()
    payment = db_session.get(JobPayment, job.payment_id)
    payment.status = "disputed"
    db_session.add(payment)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")

    with (
        patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client,
        patch(
            "coordinator_api.contexts.payments.services.payments.PaymentService.refund_payment",
            new=AsyncMock(return_value=True),
        ),
    ):
        client = mock_client.return_value
        client.get.return_value = {"nonce": 1}
        client.post.return_value = {"transaction_hash": "0xruled"}
        result = await resolve_dispute(
            request=None,
            job_id=job.id,
            req=DisputeResolution(outcome="refund", reason="output did not match the prompt"),
            session=db_session,
            user={"sub": "admin1"},
        )

        assert result["payment_status"] == "refunded"
        db_session.refresh(bond)
        assert bond.amount == Decimal("10")  # #5045: submitted, not yet executed
        await _confirm_executing(db_session, client)

    db_session.refresh(bond)
    assert bond.amount == Decimal("5")
    assert bond.meta["slash_condition"] == "fraud"


@pytest.mark.asyncio
async def test_a_refund_that_does_not_settle_leaves_the_bond_intact(db_session, slash_env):
    """A 502 keeps the ruling re-issuable, so the bond must not be spent on it."""
    from coordinator_api.contexts.infrastructure.routers.admin import resolve_dispute
    from coordinator_api.schemas import DisputeResolution

    miner = _miner(db_session)
    job = _disputable_job(db_session, miner)
    job.payment_status = "disputed"
    db_session.add(job)
    db_session.commit()
    payment = db_session.get(JobPayment, job.payment_id)
    payment.status = "disputed"
    db_session.add(payment)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")

    with (
        patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client,
        patch(
            "coordinator_api.contexts.payments.services.payments.PaymentService.refund_payment",
            new=AsyncMock(return_value=False),
        ),
        pytest.raises(HTTPException) as exc,
    ):
        await resolve_dispute(
            request=None,
            job_id=job.id,
            req=DisputeResolution(outcome="refund", reason="output did not match the prompt"),
            session=db_session,
            user={"sub": "admin1"},
        )

    assert exc.value.status_code == 502
    mock_client.assert_not_called()
    db_session.refresh(bond)
    assert bond.amount == Decimal("10")
    assert bond.status == ProviderBondStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_operator_ruling_for_release_does_not_slash(db_session, slash_env):
    """Ruling for the provider pays it and leaves its bond where it was."""
    from coordinator_api.contexts.infrastructure.routers.admin import resolve_dispute
    from coordinator_api.schemas import DisputeResolution

    miner = _miner(db_session)
    job = _disputable_job(db_session, miner)
    job.payment_status = "disputed"
    db_session.add(job)
    db_session.commit()
    payment = db_session.get(JobPayment, job.payment_id)
    payment.status = "disputed"
    db_session.add(payment)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")

    with (
        patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client,
        patch(
            "coordinator_api.contexts.payments.services.payments.PaymentService.release_payment",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await resolve_dispute(
            request=None,
            job_id=job.id,
            req=DisputeResolution(outcome="release", reason="the result matches the prompt"),
            session=db_session,
            user={"sub": "admin1"},
        )

    assert result["payment_status"] == "released"
    mock_client.assert_not_called()
    db_session.refresh(bond)
    assert bond.amount == Decimal("10")
    assert bond.status == ProviderBondStatus.ACTIVE.value


def test_malformed_slash_authority_fails_fast(db_session, monkeypatch):
    """A polluted env value (e.g. an inline `#` comment that systemd
    EnvironmentFile does not strip) must raise at construction rather than
    silently mismatching every downstream comparison."""
    monkeypatch.setenv(
        "BOND_SLASH_AUTHORITY_ADDRESS",
        "0x2222222222222222222222222222222222222222  # canonical, fixed",
    )
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    with pytest.raises(ValueError, match="not an EVM address"):
        BondSlashingService(db_session)


def test_valid_slash_authority_canonicalises(db_session, monkeypatch):
    monkeypatch.setenv("BOND_SLASH_AUTHORITY_ADDRESS", "0x2222222222222222222222222222222222222222")
    monkeypatch.setenv("BOND_BURN_ADDRESS", "0x3333333333333333333333333333333333333333")
    service = BondSlashingService(db_session)
    assert service.slash_authority == "0x2222222222222222222222222222222222222222"


# ---------------------------------------------------------------------------
# #779: the nonce counter is per process — two workers must not collide
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_workers_sign_distinct_nonces_via_mempool(db_session, slash_env, monkeypatch):
    """Worker 1's slash is visible in the mempool when worker 2 (fresh process
    counter) signs its own — the second takes the next free nonce instead of
    reusing the pending one."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    miner = _miner(db_session)
    job1 = _bonded_job(db_session)
    job1.assigned_miner_id = miner.id
    db_session.add(job1)
    job2 = _bonded_job(db_session)
    job2.assigned_miner_id = miner.id
    db_session.add(job2)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    submitted: list[int] = []

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {"transactions": [{"from": signer, "nonce": n} for n in submitted], "raw_window_truncated": False}
        return {}

    def _post(url, json=None, **_kw):
        submitted.append(json["nonce"])
        return {"transaction_hash": f"0xslash{json['nonce']}"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post

        monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
        r1 = await BondSlashingService(db_session).slash(job1, SlashingCondition.BAD_RESULT, "bad")
        monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)  # worker 2's fresh process counter
        r2 = await BondSlashingService(db_session).slash(job2, SlashingCondition.BAD_RESULT, "bad")

    # #5045: both slashes are in flight, not executed — the nonce sequence
    # this test pins is unchanged.
    assert r1["slashed"] is False and r2["slashed"] is False
    assert "submitted" in r1["reason"] and "submitted" in r2["reason"]
    assert submitted == [5, 6]


@pytest.mark.asyncio
async def test_nonce_refusal_resubmits_once_then_succeeds(db_session, slash_env, monkeypatch):
    """A 'nonce slot occupied' refusal drops the cached counter, re-reads
    chain+mempool, re-signs and resubmits exactly once (#779)."""
    from aitbc.exceptions import NetworkError
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    occupier_in_mempool: list[bool] = []

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            pending = [{"from": signer, "nonce": 5}] if occupier_in_mempool else []
            return {"transactions": pending, "raw_window_truncated": False}
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        if len(posts) == 1:
            occupier_in_mempool.append(True)
            raise NetworkError(f"POST request failed: 400 nonce slot ({signer}, 5) already occupied by 0xabc")
        return {"transaction_hash": "0xretry"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert "submitted" in result["reason"]
    rows = db_session.exec(select(PendingBondSlash)).all()
    assert [r.submitted_tx_hash for r in rows] == ["0xretry"]
    assert posts == [5, 6]


@pytest.mark.asyncio
async def test_nonce_refusal_twice_returns_unslashed(db_session, slash_env, monkeypatch):
    """A second nonce refusal gives up and reports the slash unslashed —
    exactly one resubmit, never a silent drop (#779)."""
    from aitbc.exceptions import NetworkError
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            return {"transactions": [], "raw_window_truncated": False}
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        raise NetworkError(f"POST request failed: 400 nonce slot ({signer}, {json['nonce']}) already occupied by 0xabc")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert result["reason"] == "nonce refused twice"
    assert client.post.call_count == 2


@pytest.mark.asyncio
async def test_nonce_reads_all_fail_never_submits(db_session, slash_env, monkeypatch):
    """#2999: when the account nonce read AND the mempool probe both fail there
    is no chain truth — the service must refuse to sign rather than submit a
    fabricated nonce-0 that the chain rejects anyway. Live specimen: pending
    slash ps_11592adc001a burned two of three attempts on nonces 0 and 1."""
    from aitbc.exceptions import NetworkError
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = NetworkError("GET request failed: read timed out")
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert client.post.call_count == 0
    assert "nonce" in str(result.get("error", "")).lower()


@pytest.mark.asyncio
async def test_nonce_account_fail_uses_mempool_pending(db_session, slash_env, monkeypatch):
    """#2999: a pending mempool entry is still chain-derived truth — when the
    sealed-nonce read fails but the probe sees the signer's mempool tx, the
    slash proceeds on the pending-derived nonce."""
    from aitbc.exceptions import NetworkError
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            raise NetworkError("GET request failed: read timed out")
        if "/mempool" in url:
            return {"transactions": [{"from": signer, "nonce": 7}], "raw_window_truncated": False}
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        return {"transaction_hash": "0xpending"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert "submitted" in result["reason"]
    assert posts == [8]  # max(pending 7) + 1


@pytest.mark.asyncio
async def test_nonce_account_ok_ignores_mempool_failure(db_session, slash_env, monkeypatch):
    """#2999: a healthy account-nonce read stands on its own — mempool probe
    failure degrades to the sealed nonce, and the submit retry covers the
    admitted-but-unlisted window (pre-existing contract, pinned)."""
    from aitbc.exceptions import NetworkError
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 5}
        if "/mempool" in url:
            raise NetworkError("GET request failed: read timed out")
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        return {"transaction_hash": "0xsealed"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert "submitted" in result["reason"]
    assert posts == [5]


@pytest.mark.asyncio
async def test_nonce_account_missing_nonce_defers_no_sign(db_session, slash_env, monkeypatch):
    """#3015: HTTP 200 with no `nonce` property is a malformed response, not
    nonce 0 — with no mempool fallback the slash must defer retryable and
    never sign or submit (a fabricated nonce burns the bounded attempts)."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"address": "0xabc", "balance": 0}  # 200, but no nonce
        if "/mempool" in url:
            return {"transactions": [], "raw_window_truncated": False}
        return {}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert client.post.call_count == 0
    assert "nonce" in str(result.get("error", "")).lower()


@pytest.mark.asyncio
async def test_nonce_account_explicit_zero_proceeds(db_session, slash_env, monkeypatch):
    """#3015/#2999: an explicit ``nonce: 0`` in the account response is real
    chain truth — the slash signs and submits nonce 0."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": 0}
        if "/mempool" in url:
            return {"transactions": [], "raw_window_truncated": False}
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        return {"transaction_hash": "0xzero"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert "submitted" in result["reason"]
    assert posts == [0]


@pytest.mark.asyncio
async def test_nonce_account_malformed_uses_mempool_pending(db_session, slash_env, monkeypatch):
    """#3015: a malformed account nonce (non-integer) is no account source —
    when the mempool probe sees the signer's pending tx the slash proceeds
    on the pending-derived nonce, same as a failed account read."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    signer = os.environ["BOND_SLASH_AUTHORITY_ADDRESS"]
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": "seven"}  # 200 but not an integer nonce
        if "/mempool" in url:
            return {"transactions": [{"from": signer, "nonce": 7}], "raw_window_truncated": False}
        return {}

    posts: list[int] = []

    def _post(url, json=None, **_kw):
        posts.append(json["nonce"])
        return {"transaction_hash": "0xpending"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert "submitted" in result["reason"]
    assert posts == [8]  # max(pending 7) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_nonce", ["5", None, -1, True])
async def test_nonce_account_malformed_nonce_variants_defer(db_session, slash_env, monkeypatch, bad_nonce):
    """#3015: string, null, negative and bool nonces are all malformed — same
    no-source defer as a missing nonce, never a fabricated nonce."""
    from coordinator_api.contexts.market.services import bond_slashing as bond_slashing_module

    monkeypatch.setattr(bond_slashing_module, "_slash_nonce", None)
    miner = _miner(db_session)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()  # sqlmodel Session is sync
    _provider_bond(db_session, miner.id, amount="10")

    def _get(url, params=None, **_kw):
        if "/rpc/account/" in url:
            return {"nonce": bad_nonce}
        if "/mempool" in url:
            return {"transactions": [], "raw_window_truncated": False}
        return {}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.side_effect = _get
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False
    assert client.post.call_count == 0
    assert "nonce" in str(result.get("error", "")).lower()


@pytest.mark.asyncio
async def test_slash_binds_proven_bond_wallet_not_live_capabilities(db_session, slash_env):
    """#1995: the slash tx provider must be the creation-verified wallet on the
    bond (meta.chain_provider), not the miner's mutable capabilities wallet —
    a post-proof capabilities change must not redirect the slash identity."""
    proven = "0x" + "ab" * 20
    drifted = "0x" + "cd" * 20
    miner = _miner(db_session, wallet=drifted)
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")
    bond.meta = {"chain_provider": proven}
    db_session.add(bond)
    db_session.commit()

    posted: list[dict] = []

    def _post(url, json=None, **_kw):
        posted.append(json)
        return {"transaction_hash": "0xproven"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 5}
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    providers = [p["payload"]["provider"] for p in posted]
    assert providers == [proven]
    assert drifted not in providers


@pytest.mark.asyncio
async def test_slash_legacy_bond_falls_back_to_capabilities_wallet(db_session, slash_env):
    """#1995: bonds predating meta.chain_provider still resolve the miner's
    registered capabilities wallet."""
    miner = _miner(db_session)  # capabilities wallet = PROVIDER_WALLET
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    _provider_bond(db_session, miner.id, amount="10")  # no meta

    posted: list[dict] = []

    def _post(url, json=None, **_kw):
        posted.append(json)
        return {"transaction_hash": "0xlegacy"}

    with patch("coordinator_api.contexts.market.services.bond_slashing.AITBCHTTPClient") as mock_client:
        client = mock_client.return_value
        client.get.return_value = {"nonce": 5}
        client.post.side_effect = _post
        result = await BondSlashingService(db_session).slash(job, SlashingCondition.BAD_RESULT, "bad")

    assert result["slashed"] is False  # #5045: in flight, not executed
    assert [p["payload"]["provider"] for p in posted] == [PROVIDER_WALLET]


@pytest.mark.asyncio
async def test_bond_for_job_finds_bond_after_capabilities_wallet_removed(db_session, slash_env):
    """#1995: _bond_for_job must not gate on the live capabilities wallet —
    the proven wallet lives on the bond, so a miner that dropped its
    capabilities wallet still has a slashable bond via provider_id."""
    miner = _miner(db_session, wallet="")
    job = _bonded_job(db_session)
    job.assigned_miner_id = miner.id
    db_session.add(job)
    db_session.commit()
    bond = _provider_bond(db_session, miner.id, amount="10")
    bond.meta = {"chain_provider": "0x" + "ef" * 20}
    db_session.add(bond)
    db_session.commit()

    service = BondSlashingService(db_session)
    found = service._bond_for_job(job)
    assert found is not None
    assert found.id == bond.id


@pytest.mark.asyncio
async def test_sweeper_pages_past_ineligible_head(db_session, slash_env):
    """#2811: >batch_size ineligible rows at the head must not starve a
    genuinely stale bonded job — the bond_required/heartbeat filters run in
    Python after the SQL LIMIT, so _find_stale_jobs must page until a short
    page (same defect class as #2699)."""
    miner = _miner(db_session)
    miner.last_heartbeat = datetime.now(UTC) - timedelta(seconds=600)
    db_session.add(miner)

    # Two ineligible head rows: RUNNING + miner + payment, but no bond
    # required — under LIMIT-before-filter they fill the batch.
    for _ in range(2):
        job = _bonded_job(db_session, bond_required=False, state="RUNNING")
        job.assigned_miner_id = miner.id
        db_session.add(job)
    eligible = _bonded_job(db_session, bond_required=True, state="RUNNING")
    eligible.assigned_miner_id = miner.id
    db_session.add(eligible)
    db_session.commit()
    _provider_bond(db_session, miner.id, amount="10")

    sweeper = BondSlashSweeper(
        interval_seconds=1,
        batch_size=2,
        session_factory=lambda: _non_closing_session(db_session),
    )
    with patch("coordinator_api.contexts.market.services.bond_slash_sweeper.BondSlashingService") as mock_svc:
        instance = mock_svc.return_value
        instance.slash = AsyncMock(return_value={"slashed": True, "amount": 1})
        counts = await sweeper.run_once()
        assert counts["slashed"] == 1
        _, args, _ = instance.slash.mock_calls[0]
        assert args[0].id == eligible.id
        assert args[1] == SlashingCondition.DOWNTIME
