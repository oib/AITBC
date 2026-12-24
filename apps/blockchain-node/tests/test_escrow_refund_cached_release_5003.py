"""#5003 pins — a dead release leg must not block the refund via the cache.

``release_payment`` marks the cached contract RELEASED in memory before
the leg settles. When the leg was admitted (inflight answer) but then
died at apply, nothing ever revisits the cache: the row stays unmarked,
yet the in-memory contract reads RELEASED, so the refund path refused
with ``400 Escrow already in final state: released`` even though no
ESCROW_RELEASE ever sealed — the buyer's refund was blocked by a ghost.

The refund gate must read chain truth instead of the cache: probe for a
sealed ESCROW_RELEASE, refuse while a release leg is still pending, and
only treat the escrow as released when the chain says so.
"""

from __future__ import annotations

import contextlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response

from aitbc_chain.contracts.escrow import EscrowState
from aitbc_chain.rpc import escrow_routes

JOB = "job-refund-5003"
LOCKED = 3_600_000  # 0.1 AIT


class _DriveState:
    def __init__(self, contract_state: EscrowState) -> None:
        self.record = SimpleNamespace(
            job_id=JOB,
            contract_id="c1",
            status="locked",
            state="funded",
            protected=False,
            amount=LOCKED,
            refunded_at=None,
            released_at=None,
            released_amount=None,
            refunded_amount=None,
            release_tx_hash=None,
            refund_tx_hash=None,
            job_tx_hash=None,
            lock_tx_hash="0xlock",
            expires_at=None,
            buyer="0x" + "11" * 20,
            provider="0x" + "22" * 20,
        )
        self.contract = SimpleNamespace(
            contract_id="c1",
            job_id=JOB,
            state=contract_state,
            refunded_amount=Decimal("0.1"),
            released_amount=Decimal("0"),
            client_address="0x" + "66" * 20,
            agent_address="0x" + "77" * 20,
        )


def _drive_mocks(
    state: _DriveState,
    sealed_release: str | None,
    pending_release: str | None,
    *,
    probe_raises: bool = False,
):
    mgr = MagicMock()
    mgr.escrow_contracts = {"c1": state.contract}
    mgr.refund_contract = AsyncMock(return_value=(True, "refunded"))
    mgr.evict_contract = MagicMock(side_effect=lambda cid: mgr.escrow_contracts.pop(cid, None))
    # #5063: after the ghost eviction the read path rebuilds the contract —
    # model the real manager's row-backed rebuild returning a FUNDED-shaped
    # contract (the mock can't exercise the rebuild itself; the real-manager
    # coverage lives in test_escrow_refund_ghost_rebuild_5063.py).
    mgr.get_or_load_contract = AsyncMock(return_value=state.contract)

    session = MagicMock()
    session.get = MagicMock(return_value=state.record)

    @contextlib.contextmanager
    def _session_scope():
        yield session

    def _find_release(*args, **kwargs):
        if probe_raises:
            raise HTTPException(status_code=503, detail="probe unavailable")
        return sealed_release

    def _find_pending(*args, **kwargs):
        if probe_raises:
            raise HTTPException(status_code=503, detail="probe unavailable")
        return pending_release

    mocks = [
        patch.object(escrow_routes, "get_escrow_manager", return_value=mgr),
        patch.object(escrow_routes, "_get_settlement_key", return_value="0xkey"),
        patch.object(escrow_routes, "_get_settlement_address", return_value="0xaddr"),
        patch.object(escrow_routes, "session_scope", _session_scope),
        patch.object(escrow_routes, "_find_contract_id", new_callable=AsyncMock, return_value="c1"),
        patch.object(escrow_routes, "_ensure_lock_sealed", new_callable=AsyncMock),
        patch.object(escrow_routes, "_refuse_v2_lock", new_callable=AsyncMock),
        patch.object(escrow_routes, "_submit_refund_tx", new_callable=AsyncMock, return_value="0xnewleg"),
        patch.object(escrow_routes, "_settlement_tx_seal_state", new_callable=AsyncMock, return_value="sealed"),
        patch.object(escrow_routes, "_find_existing_release", new_callable=AsyncMock, side_effect=_find_release),
        patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, side_effect=_find_pending),
    ]
    return mocks, mgr


class TestRefundCachedReleaseGate:
    async def _run(self, sealed_release: str | None, pending_release: str | None, *, probe_raises: bool = False):
        state = _DriveState(EscrowState.RELEASED)
        mocks, mgr = _drive_mocks(state, sealed_release, pending_release, probe_raises=probe_raises)
        response = Response()
        with contextlib.ExitStack() as stack:
            for m in mocks:
                stack.enter_context(m)
            try:
                result = await escrow_routes.refund_escrow(JOB, {"reason": "buyer_requested"}, response=response)
                outcome = ("result", result, response.status_code)
            except HTTPException as e:
                outcome = ("http", e.status_code)
        return outcome, state, mgr

    @pytest.mark.asyncio
    async def test_dead_release_leg_does_not_block_refund(self) -> None:
        # The bug pin: cached RELEASED, but the chain holds no sealed
        # ESCROW_RELEASE and nothing is pending — the cache is a ghost of a
        # leg that died at apply. The refund must proceed and the ghost
        # contract must be evicted.
        outcome, state, mgr = await self._run(None, None)
        assert outcome[0] == "result", f"expected refund to proceed, got {outcome}"
        assert outcome[1]["success"] is True
        assert outcome[1]["refund_tx_hash"] == "0xnewleg"
        mgr.evict_contract.assert_any_call("c1")

    @pytest.mark.asyncio
    async def test_sealed_release_still_refuses_with_400(self) -> None:
        # A release that actually sealed keeps the honest refusal.
        outcome, state, _mgr = await self._run("0xsealedrelease", None)
        assert outcome == ("http", 400)

    @pytest.mark.asyncio
    async def test_pending_release_refuses_with_retry(self) -> None:
        # A release leg still in flight may seal; the refund must not race
        # it — refuse with retry semantics, not a terminal 400.
        outcome, state, _mgr = await self._run(None, "0xpendingleg")
        assert outcome == ("http", 425)

    @pytest.mark.asyncio
    async def test_probe_failure_is_503_not_a_refund(self) -> None:
        # An unavailable probe must fail closed: never refund on top of an
        # unknown release state.
        outcome, state, _mgr = await self._run(None, None, probe_raises=True)
        assert outcome == ("http", 503)
