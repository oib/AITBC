"""GET /escrow/{job_id} must not report a settlement the chain has not sealed (#4860).

``release_payment``/``refund_contract`` mark the cached contract RELEASED/REFUNDED
at submit time, before the settlement leg seals. The row — promoted from sealed
chain legs on the way in — is the only settlement proof, so an unconfirmed claim
reports the row's persisted state. These pins cover the inflight window that made
``aitbc market escrow status`` read ``released`` while the release was still in
the mempool (the relay-side twin of this lie was fixed in #4856).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Escrow
from aitbc_chain.contracts.escrow import EscrowContract, EscrowManager, EscrowState
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import escrow_routes

CHAIN = "test-chain"
BUYER = "0xe8b0db006F34bf5b5d2B22553C017431E8e86e4F"
PROVIDER = "0xD4d85501E6cD447972Db19370307F1E3B1510016"
T0 = datetime(2026, 12, 18, 12, 0, 0)
LOCKED = 3_600_000  # 0.1 AIT


def _contract(job_id: str, state: EscrowState) -> EscrowContract:
    return EscrowContract(
        contract_id=f"escrow_{job_id}",
        job_id=job_id,
        client_address=BUYER,
        agent_address=PROVIDER,
        amount=Decimal("0.1"),
        fee_rate=Decimal("0.025"),
        created_at=T0.timestamp(),
        expires_at=(T0.timestamp() + 86400),
        state=state,
        milestones=[],
        current_milestone=0,
        dispute_reason=None,
        dispute_evidence=[],
        resolution=None,
        released_amount=Decimal("0.09") if state == EscrowState.RELEASED else Decimal("0"),
        refunded_amount=Decimal("0.1") if state == EscrowState.REFUNDED else Decimal("0"),
    )


def _manager_for(job_id: str, state: EscrowState) -> EscrowManager:
    mgr = EscrowManager()
    contract = _contract(job_id, state)
    mgr.escrow_contracts[contract.contract_id] = contract
    return mgr


@contextmanager
def _scope(engine):
    with Session(engine) as open_session:
        yield open_session


def _wire(monkeypatch, engine, mgr):
    monkeypatch.setattr(escrow_routes, "session_scope", lambda chain_id="": _scope(engine))
    monkeypatch.setattr(escrow_routes, "get_escrow_manager", lambda: mgr)
    monkeypatch.setattr(escrow_routes, "backfill_settlement_legs", lambda session, record: False)
    monkeypatch.setattr(escrow_routes, "promote_settled_row_from_chain", lambda session, record: False)


def _engine_with(row: Escrow | None):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    if row is not None:
        with Session(engine) as seed:
            seed.add(row)
            seed.commit()
    return engine


def _row(job_id: str, **overrides) -> Escrow:
    fields = {
        "job_id": job_id,
        "chain_id": CHAIN,
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": LOCKED,
        "status": "locked",
        "state": "funded",
        "created_at": T0,
    }
    fields.update(overrides)
    return Escrow(**fields)


@pytest.mark.asyncio
async def test_inflight_release_reads_funded_not_released(monkeypatch):
    """The #4856 evidence shape: release admitted, leg unsealed, contract marked."""
    job_id = "job-inflight-release"
    engine = _engine_with(_row(job_id))
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.RELEASED))

    result = await escrow_routes.get_escrow(job_id)

    assert result["state"] == "funded"
    assert result["released_at"] is None
    assert result["release_tx_hash"] is None
    assert result["released_amount"] == "0"


@pytest.mark.asyncio
async def test_inflight_refund_reads_funded_not_refunded(monkeypatch):
    job_id = "job-inflight-refund"
    engine = _engine_with(_row(job_id))
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.REFUNDED))

    result = await escrow_routes.get_escrow(job_id)

    assert result["state"] == "funded"
    assert result["refunded_at"] is None


@pytest.mark.asyncio
async def test_sealed_release_still_reads_released(monkeypatch):
    """Row-truth confirmation: timestamps present, claim is fact."""
    job_id = "job-sealed-release"
    engine = _engine_with(
        _row(
            job_id,
            status="released",
            state="released",
            released_at=T0,
            release_tx_hash="0xrelease",
            released_amount=3_240_000,
        )
    )
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.RELEASED))

    result = await escrow_routes.get_escrow(job_id)

    assert result["state"] == "released"
    assert result["released_at"] is not None
    assert result["release_tx_hash"] == "0xrelease"


@pytest.mark.asyncio
async def test_unconfirmed_claim_reports_the_rows_lifecycle_state(monkeypatch):
    """A persisted non-settlement state stands; NULL state reads funded."""
    job_id = "job-lifecycle-state"
    engine = _engine_with(_row(job_id, state="job_started"))
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.RELEASED))

    result = await escrow_routes.get_escrow(job_id)
    assert result["state"] == "job_started"

    legacy_id = "job-legacy-null-state"
    engine = _engine_with(_row(legacy_id, state=None))
    _wire(monkeypatch, engine, _manager_for(legacy_id, EscrowState.RELEASED))

    result = await escrow_routes.get_escrow(legacy_id)
    assert result["state"] == "funded"


@pytest.mark.asyncio
async def test_non_settlement_contract_state_passes_through(monkeypatch):
    """Lifecycle states carry no settlement claim and stay contract-sourced."""
    job_id = "job-job-started"
    engine = _engine_with(_row(job_id))
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.JOB_STARTED))

    result = await escrow_routes.get_escrow(job_id)

    assert result["state"] == "job_started"


@pytest.mark.asyncio
async def test_no_row_keeps_the_contract_answer(monkeypatch):
    """DB probe down: the contract is the only source, degraded but unchanged."""
    job_id = "job-no-row"
    engine = _engine_with(None)
    _wire(monkeypatch, engine, _manager_for(job_id, EscrowState.RELEASED))

    result = await escrow_routes.get_escrow(job_id)

    assert result["state"] == "released"
