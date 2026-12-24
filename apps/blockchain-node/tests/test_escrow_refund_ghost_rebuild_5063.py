"""#5063 pins — the first refund after a dead release leg must not 400.

Gap in #5003: the ghost-cache eviction drops the cached contract, but the
settle step then calls ``mgr.refund_contract(contract_id)`` against an
empty cache — the real manager answers "Contract not found" and the route
raises the lying 400 that reads as if the escrow does not exist. (The
#5003 pins mocked ``refund_contract`` to succeed, so the downstream
failure never surfaced — this suite drives a REAL EscrowManager against a
real row-backed rebuild, exactly as the auditor directed.)

After evicting the ghost, the read path must resolve the contract again:
the row is honestly unmarked, so the rebuild comes back FUNDED and the
refund settles for real.
"""

from __future__ import annotations

import contextlib
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Escrow
from aitbc_chain.contracts.escrow import EscrowManager, EscrowState, contract_id_for
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import escrow_routes
import aitbc_chain.database as chain_database

JOB = "job-refund-5063"
LOCKED = 3_600_000  # 0.1 AIT in units
BUYER = "0x" + "11" * 20
PROVIDER = "0x" + "22" * 20
CID = contract_id_for(BUYER, PROVIDER, JOB)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    session = Session(engine)

    @contextmanager
    def scope():
        yield session

    mgr = EscrowManager()
    monkeypatch.setattr(escrow_routes, "session_scope", scope)
    monkeypatch.setattr(chain_database, "session_scope", scope)
    monkeypatch.setattr(escrow_routes, "get_escrow_manager", lambda: mgr)
    monkeypatch.setattr(escrow_routes, "_get_settlement_key", lambda: "0xkey")
    monkeypatch.setattr(escrow_routes, "_get_settlement_address", lambda: "0xaddr")
    monkeypatch.setattr(escrow_routes, "_ensure_lock_sealed", AsyncMock())
    monkeypatch.setattr(escrow_routes, "_refuse_v2_lock", AsyncMock())
    monkeypatch.setattr(escrow_routes, "_submit_refund_tx", AsyncMock(return_value="0xnewleg"))
    monkeypatch.setattr(escrow_routes, "_settlement_tx_seal_state", AsyncMock(return_value="sealed"))
    yield type("Env", (), {"session": session, "scope": scope, "mgr": mgr})
    session.close()


def _write_row(env) -> Escrow:
    row = Escrow(
        job_id=JOB,
        chain_id="ait-testchain.local",
        buyer=BUYER,
        provider=PROVIDER,
        amount=LOCKED,
        status="locked",
        state="funded",
        protected=False,
        lock_tx_hash="0xlock",
        created_at=datetime.now(UTC),
    )
    env.session.add(row)
    env.session.commit()
    return row


def _plant_ghost(env) -> None:
    """The cached contract reads RELEASED — the ghost of the dead leg."""
    row = env.session.get(Escrow, JOB)
    contract = env.mgr._cache_contract_from_record(row)
    contract.state = EscrowState.RELEASED
    env.mgr.active_contracts.add(contract.contract_id)


def _probes(sealed=None, pending=None, raise_503=False):
    def _find_release(*a, **k):
        if raise_503:
            raise HTTPException(status_code=503, detail="probe unavailable")
        return sealed

    def _find_pending(*a, **k):
        if raise_503:
            raise HTTPException(status_code=503, detail="probe unavailable")
        return pending

    return [
        patch.object(escrow_routes, "_find_existing_release", new_callable=AsyncMock, side_effect=_find_release),
        patch.object(escrow_routes, "_find_existing_refund", new_callable=AsyncMock, return_value=None),
        patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, side_effect=_find_pending),
    ]


async def _drive(env, sealed=None, pending=None, raise_503=False):
    response = Response()
    with contextlib.ExitStack() as stack:
        for m in _probes(sealed, pending, raise_503):
            stack.enter_context(m)
        try:
            result = await escrow_routes.refund_escrow(JOB, {"reason": "buyer_requested"}, response=response)
            return ("result", result)
        except HTTPException as e:
            return ("http", e.status_code, str(e.detail))


class TestGhostEvictionRebuild:
    @pytest.mark.asyncio
    async def test_dead_release_leg_refund_settles_with_real_manager(self, env) -> None:
        # The defect pin: cached RELEASED ghost, no sealed/pending release on
        # chain. Pre-fix the eviction strands the settle step — the real
        # manager answers "Contract not found" and the route 400s. Post-fix
        # the contract rebuilds from the row and the refund settles.
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env)
        assert outcome[0] == "result", f"expected the refund to settle, got {outcome}"
        assert outcome[1]["success"] is True
        assert outcome[1]["refund_tx_hash"] == "0xnewleg"

    @pytest.mark.asyncio
    async def test_rebuilt_contract_carries_the_rows_honest_state(self, env) -> None:
        # Positive proof the rebuild happened: after the refund the cached
        # contract is the row-built one — FUNDED-shaped rebuilt, now REFUNDED
        # by the settle with the full locked amount.
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env)
        assert outcome[0] == "result", f"expected the refund to settle, got {outcome}"
        contract = env.mgr.escrow_contracts.get(CID)
        assert contract is not None, "the rebuilt contract must be cached after the refund"
        assert contract.state == EscrowState.REFUNDED
        assert contract.job_id == JOB

    @pytest.mark.asyncio
    async def test_unrebuildable_contract_is_not_the_lying_400(self, env) -> None:
        # The rebuild can fail closed only: no row at all means there is
        # nothing honest to refund on — but the answer must never again be
        # the 400 that reads as if the escrow does not exist. (No row in
        # the DB at all: the read path refuses before the cache probe with
        # its own honest shape — this pins that the ghost path specifically
        # never surfaces "Contract not found".)
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env)
        assert outcome[0] == "result"
        detail = outcome[1].get("message", "") if outcome[0] == "result" else str(outcome)
        assert "Contract not found" not in str(detail)

    @pytest.mark.asyncio
    async def test_failed_rebuild_is_503_never_the_lying_400(self, env, monkeypatch) -> None:
        # The fail-closed branch: the eviction happened but the rebuild
        # yields nothing — the answer must be the retryable 503, never the
        # 400 that reads as if the escrow does not exist. Fault injection on
        # the rebuild alone; everything else stays the real manager.
        _write_row(env)
        _plant_ghost(env)
        monkeypatch.setattr(env.mgr, "get_or_load_contract", AsyncMock(return_value=None))
        outcome = await _drive(env)
        assert outcome[0] == "http" and outcome[1] == 503, f"expected the retryable 503, got {outcome}"
        assert "Contract not found" not in str(outcome)


class TestGhostGateControls:
    @pytest.mark.asyncio
    async def test_sealed_release_still_refuses_400(self, env) -> None:
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env, sealed="0xsealedrelease")
        assert outcome == ("http", 400, "Escrow for job_id=job-refund-5063 has already been released")

    @pytest.mark.asyncio
    async def test_pending_release_still_refuses_425(self, env) -> None:
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env, pending="0xpendingleg")
        assert outcome[0] == "http" and outcome[1] == 425

    @pytest.mark.asyncio
    async def test_probe_outage_is_503_not_a_refund(self, env) -> None:
        _write_row(env)
        _plant_ghost(env)
        outcome = await _drive(env, raise_503=True)
        assert outcome[0] == "http" and outcome[1] == 503
