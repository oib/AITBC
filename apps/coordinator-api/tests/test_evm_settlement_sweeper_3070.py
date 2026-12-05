"""Tests for the EVM settlement reconcile sweeper (#3070 CRIT-2).

``EvmSettlementSweeper`` mirrors the on-chain ``AIPowerRental`` status of a
``confirmed`` EVM payment back onto the ``JobPayment``: Completed -> released,
Cancelled (consumer-win dispute resolution, #3515) -> refunded, unresolved
dispute -> disputed, everything else fails closed. The coordinator never
writes to the contract — these tests pin the read/reconcile side only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlmodel import Session

from aitbc.market.energy_pricing import FeeModel, SettlementRoute
from aitbc_shared import JobPayment
from coordinator_api.contexts.infrastructure.domain.job import Job
from coordinator_api.contexts.payments.services.evm_settlement_sweeper import EvmSettlementSweeper

CONTRACT = "0xAIPowerRental00000000000000000000000001"
CHAIN_ID = 11155111
AGREEMENT_ID = 42

_SVC = "coordinator_api.contexts.payments.services.payments"


def _minimal_quote():
    from aitbc.market.energy_pricing import EnergyQuote

    now = 1_700_000_000
    return EnergyQuote(
        domain="aitbc-energy",
        chain_id="ait-test",
        settlement_asset="AIT",
        settlement_unit_scale=10**18,
        buyer="0xBuyer0000000000000000000000000000000001",
        provider="0xProvider000000000000000000000000000001",
        job_id="job-evm",
        quote_id="quote-evm",
        settlement_route=SettlementRoute.EVM,
        resource_id="gpu-1",
        model_id="model-a",
        gpu_count=1,
        duration_seconds=3600,
        eur_per_kwh_scaled=10**18,
        tbp_watts=300,
        ait_per_eur_scaled=10**18,
        rate_version=1,
        rate_observed_at=now,
        rate_source_kind="test",
        profile_revision=1,
        evm_chain_id=CHAIN_ID,
        evm_contract=CONTRACT,
        fee_model=FeeModel.BUYER_PAYS_ON_TOP,
        issued_at=now,
        expires_at=now + 300,
        principal_units=10**18,
        net_energy_floor_units=10**18,
    )


@pytest.fixture
def sweep_session(db_engine) -> Generator[Session]:
    with Session(db_engine) as session:
        yield session


def _seed_confirmed_evm_payment(
    session: Session,
    *,
    job_id: str = "job-evm",
    payment_id: str = "pay-evm",
    payment_status: str = "confirmed",
    job_payment_status: str = "confirmed",
    job_payment_id: str | None = "pay-evm",
    created_at: datetime | None = None,
    meta_data: dict | None = None,
    with_snapshot: bool = True,
) -> tuple[Job, JobPayment]:
    job = Job(
        id=job_id,
        client_id="client-1",
        state="RUNNING",
        payload={"type": "inference", "model": "linear-1"},
        constraints={},
        payment_id=job_payment_id,
        payment_status=job_payment_status,
        requested_at=datetime.now(UTC) - timedelta(seconds=600),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    if with_snapshot:
        job.energy_quote_snapshot = _minimal_quote().to_dict(include_signature=False)
    meta = {
        "evm_tx_hash": "0xfeedface",
        "evm_chain_id": CHAIN_ID,
        "evm_contract": CONTRACT,
        "evm_agreement_id": AGREEMENT_ID,
        "energy_settlement_route": "evm",
        "energy_is_protected": True,
    }
    meta.update(meta_data or {})
    payment = JobPayment(
        id=payment_id,
        job_id=job_id,
        client_id="client-1",
        amount=Decimal("0.001"),
        currency="AITBC",
        status=payment_status,
        payment_method="evm",
        escrowed_at=None,
        created_at=created_at or (datetime.now(UTC) - timedelta(seconds=300)),
        meta_data=meta,
    )
    session.add(job)
    session.add(payment)
    session.commit()
    return job, payment


def _agreement_row(status_code: int, agreement_id: int = AGREEMENT_ID) -> list:
    """Flat getRentalAgreement return — index 8 is RentalStatus."""
    return [
        agreement_id,
        "0xProvider000000000000000000000000000001",
        "0xBuyer0000000000000000000000000000000001",
        3600,
        10**18,
        0,
        0,
        0,
        status_code,
        "model-a",
        1,
        b"\x00" * 32,
    ]


def _dispute_row(*, exists: bool = True, resolved: bool = False) -> dict:
    return {
        "exists": exists,
        "initiator": "0xBuyer",
        "reason": "r",
        "disputeTime": 1,
        "resolved": resolved,
        "resolutionAmount": 0,
    }


def _call_contract(agreement_status: int | None, dispute: dict | None = None, dispute_error: Exception | None = None):
    """Build a call_contract side_effect for getRentalAgreement/getDisputeInfo."""

    def _call(contract_address, abi, function_name, args=None, block_identifier=None):
        if function_name == "getRentalAgreement":
            if agreement_status is None:
                raise RuntimeError("rpc down")
            return _agreement_row(agreement_status)
        if function_name == "getDisputeInfo":
            if dispute_error is not None:
                raise dispute_error
            return dispute if dispute is not None else _dispute_row()
        raise AssertionError(f"unexpected contract call: {function_name}")

    return _call


def _rpc_settings():
    return patch(
        f"{_SVC}.settings",
        **{"eth_rpc_url": "http://127.0.0.1:8545", "energy_pricing_chain_id": CHAIN_ID},
    )


def _patched_call_contract(side_effect):
    return patch("aitbc.ethereum_rpc.EthereumRPCClient.call_contract", side_effect=side_effect)


def _sweeper(session: Session, **kwargs) -> EvmSettlementSweeper:
    return EvmSettlementSweeper(session_factory=lambda: session, min_age_seconds=0, **kwargs)


def test_completed_agreement_releases_payment_and_syncs_job(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(2)):
        counts = asyncio.run(sweeper.run_once())
    assert counts["released"] == 1
    payment = sweep_session.get(JobPayment, "pay-evm")
    assert payment.status == "released"
    assert payment.released_at is not None
    job = sweep_session.get(Job, "job-evm")
    assert job.payment_status == "released"
    assert job.payment_id == "pay-evm"


def test_active_agreement_stays_confirmed(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(1)):
        counts = asyncio.run(sweeper.run_once())
    assert counts["active"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "confirmed"
    assert sweep_session.get(Job, "job-evm").payment_status == "confirmed"


def test_unresolved_dispute_marks_payment_disputed(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(3, dispute=_dispute_row(resolved=False))):
        counts = asyncio.run(sweeper.run_once())
    assert counts["disputed"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "disputed"
    assert sweep_session.get(Job, "job-evm").payment_status == "disputed"


def test_resolved_dispute_releases_payment(sweep_session) -> None:
    """Pre-#3515 defensive path: a resolved dispute on a still-Disputed
    agreement means the funds moved without a status flip -> released.
    Unreachable on the current contract (resolveDispute now flips status
    to Completed/Cancelled atomically) but pinned so the read stays honest."""
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(3, dispute=_dispute_row(resolved=True))):
        counts = asyncio.run(sweeper.run_once())
    assert counts["released"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "released"


def test_disputed_agreement_with_unreadable_dispute_fails_closed(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(3, dispute_error=RuntimeError("rpc down"))):
        counts = asyncio.run(sweeper.run_once())
    assert counts["error"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "confirmed"


def test_cancelled_agreement_refunds_payment(sweep_session) -> None:
    """#3515: consumer-win resolveDispute flips status to Cancelled — the
    deposit went back to the buyer, so the payment mirrors refunded (and
    leaves the dispatch gate) rather than sticking at confirmed."""
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(4)):  # Cancelled
        counts = asyncio.run(sweeper.run_once())
    assert counts["refunded"] == 1
    payment = sweep_session.get(JobPayment, "pay-evm")
    assert payment.status == "refunded"
    assert payment.refunded_at is not None
    job = sweep_session.get(Job, "job-evm")
    assert job.payment_status == "refunded"
    assert job.payment_id == "pay-evm"


def test_unexpected_onchain_status_stays_confirmed(sweep_session) -> None:
    """Expired/Created on a confirmed payment is anomalous — never guessed."""
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(5)):  # Expired
        counts = asyncio.run(sweeper.run_once())
    assert counts["error"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "confirmed"


def test_rpc_failure_stays_confirmed(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(None)):
        counts = asyncio.run(sweeper.run_once())
    assert counts["error"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "confirmed"


def test_dry_run_reads_but_never_writes(sweep_session, monkeypatch) -> None:
    _seed_confirmed_evm_payment(sweep_session)
    monkeypatch.setenv("COORDINATOR_EVM_SETTLEMENT_SWEEP_DRY_RUN", "true")
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(2)):
        counts = asyncio.run(sweeper.run_once())
    assert counts["skipped"] == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "confirmed"
    assert sweep_session.get(Job, "job-evm").payment_status == "confirmed"


def test_non_candidates_are_ignored(sweep_session) -> None:
    """Only confirmed + evm + agreement-id + job-arbitrated rows are candidates."""
    _seed_confirmed_evm_payment(sweep_session)  # the one real candidate
    # pending EVM payment — not confirmed yet.
    _seed_confirmed_evm_payment(
        sweep_session,
        job_id="job-pending",
        payment_id="pay-pending",
        payment_status="pending",
        job_payment_status="pending",
    )
    # confirmed but non-EVM payment method.
    _seed_confirmed_evm_payment(
        sweep_session,
        job_id="job-token",
        payment_id="pay-token",
        payment_status="confirmed",
        job_payment_status="confirmed",
    )
    token = sweep_session.get(JobPayment, "pay-token")
    token.payment_method = "aitbc_token"
    sweep_session.add(token)
    sweep_session.commit()
    # confirmed EVM payment with no agreement id in meta.
    no_agreement = JobPayment(
        id="pay-noagree",
        job_id="job-noagree",
        client_id="client-1",
        amount=Decimal("0.001"),
        currency="AITBC",
        status="confirmed",
        payment_method="evm",
        escrowed_at=None,
        created_at=datetime.now(UTC) - timedelta(seconds=300),
        meta_data={"evm_contract": CONTRACT},
    )
    job_noagree = Job(
        id="job-noagree",
        client_id="client-1",
        state="RUNNING",
        payload={"type": "inference"},
        constraints={},
        payment_id="pay-noagree",
        payment_status="confirmed",
        requested_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(seconds=600),
    )
    # Job already bound to a DIFFERENT payment — arbitration excludes it.
    _seed_confirmed_evm_payment(
        sweep_session,
        job_id="job-other",
        payment_id="pay-other",
        job_payment_id="pay-different",
        job_payment_status="confirmed",
    )
    sweep_session.add(no_agreement)
    sweep_session.add(job_noagree)
    sweep_session.commit()

    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(2)) as m:
        counts = asyncio.run(sweeper.run_once())
    assert counts["candidates"] == 1
    # Only the real candidate's agreement was read.
    assert m.call_count == 1
    assert sweep_session.get(JobPayment, "pay-evm").status == "released"
    assert sweep_session.get(JobPayment, "pay-pending").status == "pending"
    assert sweep_session.get(JobPayment, "pay-token").status == "confirmed"
    assert sweep_session.get(JobPayment, "pay-other").status == "confirmed"


def test_min_age_filters_fresh_payments(sweep_session) -> None:
    _seed_confirmed_evm_payment(sweep_session, created_at=datetime.now(UTC))
    sweeper = EvmSettlementSweeper(session_factory=lambda: sweep_session, min_age_seconds=3600)
    counts = asyncio.run(sweeper.run_once())
    assert counts["candidates"] == 0


def test_disputed_payment_cancelled_resolution_refunds(sweep_session) -> None:
    """#4209: a payment already mirrored to ``disputed`` must stay a
    candidate — a consumer-win resolveDispute (Cancelled) lands
    ``refunded`` instead of leaving a live row that blocks create_payment."""
    _seed_confirmed_evm_payment(sweep_session, payment_status="disputed", job_payment_status="disputed")
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(4)):  # Cancelled
        counts = asyncio.run(sweeper.run_once())
    assert counts["refunded"] == 1
    payment = sweep_session.get(JobPayment, "pay-evm")
    assert payment.status == "refunded"
    assert payment.refunded_at is not None
    job = sweep_session.get(Job, "job-evm")
    assert job.payment_status == "refunded"


def test_disputed_payment_completed_resolution_releases(sweep_session) -> None:
    """#4209: provider-win resolveDispute (Completed) lands ``released``."""
    _seed_confirmed_evm_payment(sweep_session, payment_status="disputed", job_payment_status="disputed")
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(2)):  # Completed
        counts = asyncio.run(sweeper.run_once())
    assert counts["released"] == 1
    payment = sweep_session.get(JobPayment, "pay-evm")
    assert payment.status == "released"
    assert payment.released_at is not None
    job = sweep_session.get(Job, "job-evm")
    assert job.payment_status == "released"


def test_still_disputed_payment_is_candidate_but_not_rewritten(sweep_session) -> None:
    """#4209: an unresolved dispute on an already-disputed payment is read
    (candidate) but the mirrored outcome matches, so nothing is rewritten."""
    _seed_confirmed_evm_payment(sweep_session, payment_status="disputed", job_payment_status="disputed")
    sweeper = _sweeper(sweep_session)
    with _rpc_settings(), _patched_call_contract(_call_contract(3, dispute=_dispute_row(resolved=False))) as m:
        counts = asyncio.run(sweeper.run_once())
    assert counts["candidates"] == 1
    assert counts["skipped"] == 1
    assert m.call_count == 2  # getRentalAgreement + getDisputeInfo
    payment = sweep_session.get(JobPayment, "pay-evm")
    assert payment.status == "disputed"
    assert payment.updated_at is not None
