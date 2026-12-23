"""#5111 pins — AUDIT-BN-ESCROW-BOTH-LEGS-PENDING-1.

The node accepts a release while a refund for the same escrow waits in the
pool — and after an RPC restart (cache empty) accepts a refund while a
release waits. Both callers hear "admitted, waiting for the block"; one of
them is stranded until the other seals or drops. No double payment — the
chain refuses the second at apply — but the admission answer is a lie.

The audit's matrix, all four rows must answer 425 and send nothing:

| waiting | then | pre-fix |
|---|---|---|
| release | refund (cache RELEASED — control) | 425 already |
| release | refund (cache empty — the restart row) | **sent** |
| refund | release | **sent** |
| refund | release (cache empty) | **sent** |

The fix: both routes probe the pool for the OTHER leg type whenever the row
is not settled — the refund side no longer conditions the probe on the
cache claiming RELEASED (a restart empties that cache), and the release
side gains the symmetric probe it never had. Probe outage fails closed
(503) — settlement on top of an unknown cross-leg state is never right.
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

JOB = "job-5111"
LOCKED = 3_600_000


class _DriveState:
    """Row + cache shape both routes read. ``contract_state=None`` simulates
    the post-restart world: no cached contract at all."""

    def __init__(self, contract_state: EscrowState | None) -> None:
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
            refund_tx_hash=None,
            release_tx_hash=None,
            locked_at=None,
        )
        self.contract = None
        if contract_state is not None:
            self.contract = SimpleNamespace(
                state=contract_state,
                refunded_amount=Decimal("0"),
                released_amount=Decimal("0"),
            )


def _make_mgr(state: _DriveState):
    mgr = MagicMock()
    mgr.escrow_contracts = {"c1": state.contract} if state.contract is not None else {}
    mgr.active_contracts = {"c1"}
    mgr.evict_contract = MagicMock()
    mgr.refund_contract = AsyncMock(return_value=(True, "refunded"))
    mgr.release_payment = AsyncMock(return_value=(True, "released"))
    return mgr


def _base_mocks(state: _DriveState, pending_map: dict[str, str | None], *, probe_raises: bool = False):
    """Mocks shared by both drives. ``pending_map`` keys the tx type the
    probe is asked about — ESCROW_RELEASE or ESCROW_REFUND."""
    mgr = _make_mgr(state)
    session = MagicMock()
    session.get.return_value = state.record

    @contextlib.contextmanager
    def _session_scope():
        yield session

    async def _find_pending(job_id, tx_type, **kwargs):
        if probe_raises:
            raise HTTPException(status_code=503, detail="probe unavailable")
        return pending_map.get(tx_type)

    mocks = [
        patch.object(escrow_routes, "get_escrow_manager", return_value=mgr),
        patch.object(escrow_routes, "_get_settlement_key", return_value="0xkey"),
        patch.object(escrow_routes, "_get_settlement_address", return_value="0xaddr"),
        patch.object(escrow_routes, "_settlement_signing_ready", return_value=True),
        patch.object(escrow_routes, "session_scope", _session_scope),
        patch.object(escrow_routes, "_find_contract_id", new_callable=AsyncMock, return_value="c1"),
        patch.object(escrow_routes, "_ensure_lock_sealed", new_callable=AsyncMock),
        patch.object(escrow_routes, "_refuse_v2_lock", new_callable=AsyncMock),
        patch.object(escrow_routes, "_settlement_tx_seal_state", new_callable=AsyncMock, return_value="sealed"),
        patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, side_effect=_find_pending),
        patch.object(escrow_routes, "_find_existing_release", new_callable=AsyncMock, return_value=None),
        patch.object(escrow_routes, "_find_existing_refund", new_callable=AsyncMock, return_value=None),
    ]
    return mocks, mgr


async def _drive_refund(state, pending_map, *, probe_raises=False):
    mocks, mgr = _base_mocks(state, pending_map, probe_raises=probe_raises)
    submit = patch.object(escrow_routes, "_submit_refund_tx", new_callable=AsyncMock, return_value="0xrefund")
    response = Response()
    with contextlib.ExitStack() as stack:
        for m in mocks + [submit]:
            stack.enter_context(m)
        try:
            result = await escrow_routes.refund_escrow(JOB, {"reason": "buyer_requested"}, response=response)
            return ("result", result, response.status_code)
        except HTTPException as e:
            return ("http", e.status_code, None)


async def _drive_release(state, pending_map, *, probe_raises=False):
    mocks, mgr = _base_mocks(state, pending_map, probe_raises=probe_raises)
    # The settle impl is deep chain machinery — mock it shallow. The wrapper
    # itself stays real: the cross-leg probe lives in it, so the pins exercise
    # the production wiring rather than a mock of it.
    extra = [
        patch.object(
            escrow_routes,
            "_release_settle_locked_impl",
            new_callable=AsyncMock,
            return_value={"success": True, "message": "in flight"},
        ),
    ]
    response = Response()
    with contextlib.ExitStack() as stack:
        for m in mocks + extra:
            stack.enter_context(m)
        try:
            result = await escrow_routes.release_escrow(JOB, {}, response)
            return ("result", result, response.status_code)
        except HTTPException as e:
            return ("http", e.status_code, None)


class TestRefundRouteCrossLegProbe:
    """The audit's rows 1-2: a release waits in the pool."""

    @pytest.mark.asyncio
    async def test_pending_release_refuses_refund_with_empty_cache(self) -> None:
        """The restart row: no cached contract, but a release leg is pending —
        pre-fix the refund went out because the probe only ran when the cache
        claimed RELEASED."""
        state = _DriveState(None)  # empty cache — post-restart
        outcome = await _drive_refund(state, {"ESCROW_RELEASE": "0xpendingrel"})
        assert outcome[0] == "http", f"expected refusal, got result: {outcome}"
        assert outcome[1] == 425, f"expected 425, got {outcome}"

    @pytest.mark.asyncio
    async def test_pending_release_refuses_refund_with_released_cache(self) -> None:
        """Control: the cache-RELEASED path already refuses — must keep doing so."""
        state = _DriveState(EscrowState.RELEASED)
        outcome = await _drive_refund(state, {"ESCROW_RELEASE": "0xpendingrel"})
        assert outcome[0] == "http"
        assert outcome[1] == 425

    @pytest.mark.asyncio
    async def test_no_pending_release_proceeds(self) -> None:
        """Control: nothing in flight — the refund settles normally."""
        state = _DriveState(None)
        outcome = await _drive_refund(state, {})
        assert outcome[0] == "result", f"expected settlement, got {outcome}"

    @pytest.mark.asyncio
    async def test_probe_outage_fails_closed(self) -> None:
        """strict probe semantics on the new unconditional check: an unknown
        cross-leg state refuses rather than settles on top of it."""
        state = _DriveState(None)
        outcome = await _drive_refund(state, {}, probe_raises=True)
        assert outcome[0] == "http"
        assert outcome[1] == 503


class TestReleaseRouteCrossLegProbe:
    """The audit's rows 3-4: a refund waits in the pool."""

    @pytest.mark.asyncio
    async def test_pending_refund_refuses_release(self) -> None:
        """The release route never had the symmetric probe — pre-fix the
        release went out on top of the waiting refund."""
        state = _DriveState(EscrowState.JOB_COMPLETED)
        outcome = await _drive_release(state, {"ESCROW_REFUND": "0xpendingref"})
        assert outcome[0] == "http", f"expected refusal, got result: {outcome}"
        assert outcome[1] == 425, f"expected 425, got {outcome}"

    @pytest.mark.asyncio
    async def test_pending_refund_refuses_release_empty_cache(self) -> None:
        state = _DriveState(None)
        outcome = await _drive_release(state, {"ESCROW_REFUND": "0xpendingref"})
        assert outcome[0] == "http"
        assert outcome[1] == 425

    @pytest.mark.asyncio
    async def test_no_pending_refund_proceeds(self) -> None:
        """Control: nothing in flight — the release settles normally."""
        state = _DriveState(EscrowState.JOB_COMPLETED)
        outcome = await _drive_release(state, {})
        assert outcome[0] == "result", f"expected settlement, got {outcome}"

    @pytest.mark.asyncio
    async def test_probe_outage_fails_closed_release(self) -> None:
        state = _DriveState(EscrowState.JOB_COMPLETED)
        outcome = await _drive_release(state, {}, probe_raises=True)
        assert outcome[0] == "http"
        assert outcome[1] == 503
