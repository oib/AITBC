"""#4861 pins — the refund row marks only on seal; inflight gets 202.

The release path learned in #4491/#3502 that mempool admission is not
settlement: ``_release_seal_gate`` defers the row mark until the leg
verifies sealed, answers 202 inflight while pending, and rolls back on a
provably dead leg. The refund path never got the same surgery — it wrote
``refunded_at``/``status=refunded``/``refund_tx_hash`` the moment
``_submit_refund_tx`` returned an admitted hash, so the row itself lied
during inflight refunds (the deepest layer of the lie family: #4856 killed
it in the relay, #4860 in the GET, this kills it at the source).

These pins drive ``refund_escrow`` end-to-end with the seal probe mocked,
mirroring ``test_escrow_release_delta_3502.py``.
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

JOB = "job-refund-4861"
LOCKED = 3_600_000  # 0.1 AIT


class _DriveState:
    def __init__(self) -> None:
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
            state=EscrowState.FUNDED,
            refunded_amount=Decimal("0.1"),
            released_amount=Decimal("0"),
            client_address="0x" + "66" * 20,
            agent_address="0x" + "77" * 20,
        )


def _drive_mocks(state: _DriveState, seal_state: str, submit_hash: str | None):
    mgr = MagicMock()
    mgr.escrow_contracts = {"c1": state.contract}
    mgr.refund_contract = AsyncMock(return_value=(True, "refunded"))
    mgr.evict_contract = MagicMock()

    session = MagicMock()
    session.get = MagicMock(return_value=state.record)

    @contextlib.contextmanager
    def _session_scope():
        yield session

    mocks = [
        patch.object(escrow_routes, "get_escrow_manager", return_value=mgr),
        patch.object(escrow_routes, "_get_settlement_key", return_value="0xkey"),
        patch.object(escrow_routes, "_get_settlement_address", return_value="0xaddr"),
        patch.object(escrow_routes, "session_scope", _session_scope),
        patch.object(escrow_routes, "_find_contract_id", new_callable=AsyncMock, return_value="c1"),
        patch.object(escrow_routes, "_ensure_lock_sealed", new_callable=AsyncMock),
        patch.object(escrow_routes, "_refuse_v2_lock", new_callable=AsyncMock),
        patch.object(escrow_routes, "_submit_refund_tx", new_callable=AsyncMock, return_value=submit_hash),
        patch.object(escrow_routes, "_settlement_tx_seal_state", new_callable=AsyncMock, return_value=seal_state),
        # #5111: the cross-leg probe is outside-world — no pending counter-leg
        # in these scenarios (a probe hit here would mask the seal-gate drives).
        patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, return_value=None),
    ]
    return mocks, mgr


class TestRefundSealGatedMarking:
    async def _run(self, seal_state: str, submit_hash: str | None = "0xnewleg"):
        state = _DriveState()
        mocks, mgr = _drive_mocks(state, seal_state, submit_hash)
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
    async def test_pending_leg_answers_202_inflight_and_marks_nothing(self) -> None:
        # #4861: an admitted-but-unsealed refund leg is not a rejection — the
        # caller gets 202 + the inflight payload carrying the tx hash, and the
        # row stays unmarked (it is promoted from the sealed leg later).
        outcome, state, _mgr = await self._run("pending")
        assert outcome[0] == "result"
        result, status = outcome[1], outcome[2]
        assert status == 202
        assert result["inflight"] is True
        assert result["success"] is False
        assert result["refund_tx_hash"] == "0xnewleg"
        assert result["settlement_status"] == "inflight"
        # a consumer that predates the inflight contract must fail safe: the
        # payload must not look like a settled refund
        assert result["refunded_at"] is None
        assert state.record.refunded_at is None
        assert state.record.status == "locked"
        assert state.record.state == "funded"
        assert state.record.refund_tx_hash is None

    @pytest.mark.asyncio
    async def test_rejected_leg_rolls_back_unmarked(self) -> None:
        outcome, state, mgr = await self._run("rejected")
        assert outcome[0] == "result"
        assert outcome[1]["settlement_status"] == "unsettled"
        assert outcome[1]["success"] is False
        assert state.record.refunded_at is None
        assert state.record.refund_tx_hash is None
        mgr.evict_contract.assert_called_once_with("c1")

    @pytest.mark.asyncio
    async def test_absent_leg_rolls_back_unmarked(self) -> None:
        outcome, state, mgr = await self._run("absent")
        assert outcome[0] == "result"
        assert outcome[1]["settlement_status"] == "unsettled"
        assert state.record.refunded_at is None
        mgr.evict_contract.assert_called_once_with("c1")

    @pytest.mark.asyncio
    async def test_sealed_leg_marks_row(self) -> None:
        outcome, state, _mgr = await self._run("sealed")
        assert outcome[0] == "result"
        assert outcome[1]["success"] is True
        assert outcome[1]["refund_tx_hash"] == "0xnewleg"
        assert outcome[2] == 200
        assert state.record.refunded_at is not None
        assert state.record.status == "refunded"
        assert state.record.state == "refunded"
        assert state.record.refund_tx_hash == "0xnewleg"

    @pytest.mark.asyncio
    async def test_probe_failure_is_503_not_a_mark(self) -> None:
        outcome, state, _mgr = await self._run("unknown")
        assert outcome == ("http", 503)
        assert state.record.refunded_at is None

    @pytest.mark.asyncio
    async def test_no_hash_still_reports_unsettled(self) -> None:
        # The pre-existing failure path keeps its shape through the shared
        # unsettled result — no hash, no seal probe, contract evicted.
        outcome, state, mgr = await self._run("sealed", submit_hash=None)
        assert outcome[0] == "result"
        assert outcome[1]["success"] is False
        assert outcome[1]["settlement_status"] == "unsettled"
        assert state.record.refunded_at is None
        mgr.evict_contract.assert_called_once_with("c1")
