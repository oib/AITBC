"""#3502 pins — release leg pays the unpaid delta; row marks only on seal.

Live evidence (hub chain.db, leg ``s75-escopts-20261121``): lock 18,000,000
sealed a first ESCROW_RELEASE of 17,550,000 (provider entitlement = billed
gross less the 2.5% fee); a second release then submitted the *same
cumulative* 17,550,000 — the apply-side v23 obligation bound correctly
rejected it ("exceeds remaining obligation 450000"), and the route still
marked the row ``released`` with the dead hash.

Two defects pinned here:

1. ``_release_leg_plan`` derives the leg amount from sealed chain legs —
   ``min(entitlement − sealed releases, locked − settled)`` — instead of
   the cumulative entitlement. ``settlement_legs_from_chain`` now counts
   only ``status='confirmed'`` applies, so a rejected tx can no longer
   inflate the settled sums (that is also what wrote released_amount
   35,100,000 = 17.55M + the rejected 17.55M).
2. The route marks ``released``/``release_tx_hash`` only after the
   submitted hash verifies sealed: pending → 202 inflight (#4491), rejected/absent →
   unsettled rollback, probe failure → 503.
"""

from __future__ import annotations

import contextlib
import importlib
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Transaction
from aitbc_chain.contracts.escrow import settlement_legs_from_chain
from aitbc_chain.metadata import chain_metadata

CHAIN = "test-chain-3502"
JOB = "job-3502"
LOCKED = 18_000_000
PAID = 17_550_000


def _reload_routes():
    from aitbc_chain.rpc import escrow_routes

    importlib.reload(escrow_routes)
    return escrow_routes


@pytest.fixture
def release_key():
    return "0x2222222222222222222222222222222222222222222222222222222222222222"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    chain_metadata.create_all(engine)
    with Session(engine) as open_session:
        yield open_session


def _tx(session, tx_type: str, action: str, value: int, tx_hash: str, status: str = "confirmed") -> None:
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            sender="0x" + "11" * 20,
            recipient="0x" + "22" * 20,
            type=tx_type,
            value=value,
            status=status,
            block_height=100 if status == "confirmed" else None,
            created_at=datetime.now(UTC),
            payload={"action": action, "job_id": JOB},
        )
    )
    session.commit()


class TestSettlementLegsConfirmedOnly:
    def test_rejected_release_not_counted_as_settled(self, session) -> None:
        """The live row's released_amount read 35.1M because the rejected
        duplicate was summed alongside the confirmed leg."""
        _tx(session, "ESCROW_LOCK", "escrow_lock", LOCKED, "0xlock")
        _tx(session, "ESCROW_RELEASE", "escrow_release", PAID, "0xpaid")
        _tx(session, "ESCROW_RELEASE", "escrow_release", PAID, "0xdead", status="rejected")
        legs = settlement_legs_from_chain(session, JOB)
        assert legs is not None
        assert legs["released_amount"] == PAID
        assert legs["locked_amount"] == LOCKED
        assert legs["release_tx_hash"] == "0xpaid"


class TestReleaseLegPlan:
    def _plan_with_legs(self, session, monkeypatch, legs_txs):
        for args in legs_txs:
            _tx(session, *args)
        escrow_routes = _reload_routes()
        release_mod = importlib.import_module("aitbc_chain.rpc.escrow_routes_release")

        @contextlib.contextmanager
        def _scope():
            yield session

        monkeypatch.setattr(escrow_routes, "session_scope", _scope)
        return release_mod._release_leg_plan

    def test_first_release_pays_cumulative(self, session, monkeypatch) -> None:
        plan_fn = self._plan_with_legs(session, monkeypatch, [])
        plan = plan_fn(JOB, Decimal("0.5"))
        assert plan is not None
        assert plan.leg_amount == Decimal("0.5")
        assert plan.sealed_release_hash is None

    def test_partially_settled_pays_delta_not_cumulative(self, session, monkeypatch) -> None:
        # Locked 0.5 AIT (18M units), provider already paid 17.55M units of
        # a 17.55M-unit entitlement: nothing left to pay — the plan must not
        # re-submit the cumulative figure the obligation bound rejects.
        plan_fn = self._plan_with_legs(
            session,
            monkeypatch,
            [
                ("ESCROW_LOCK", "escrow_lock", LOCKED, "0xlock"),
                ("ESCROW_RELEASE", "escrow_release", PAID, "0xpaid"),
            ],
        )
        entitlement_ait = Decimal(PAID) / Decimal(36_000_000)
        plan = plan_fn(JOB, entitlement_ait)
        assert plan is not None
        assert plan.leg_amount == Decimal(0)
        assert plan.sealed_release_hash == "0xpaid"
        assert plan.cumulative_units == PAID

    def test_delta_bounded_by_remaining_obligation(self, session, monkeypatch) -> None:
        # Entitlement exceeds what the obligation still allows: a prior
        # refund consumed part of the lock, so the leg is capped at
        # locked − settled rather than entitlement − settled.
        plan_fn = self._plan_with_legs(
            session,
            monkeypatch,
            [
                ("ESCROW_LOCK", "escrow_lock", LOCKED, "0xlock"),
                ("ESCROW_RELEASE", "escrow_release", 10_000_000, "0xrel1"),
                ("ESCROW_REFUND", "escrow_refund", 6_000_000, "0xref1"),
            ],
        )
        # entitlement 17.55M units; obligation remaining = 18M − 10M − 6M = 2M
        plan = plan_fn(JOB, Decimal("0.4875"))
        assert plan is not None
        assert plan.leg_amount == Decimal(2_000_000) / Decimal(36_000_000)
        assert plan.cumulative_units == 12_000_000

    def test_lookup_failure_falls_back_to_cumulative(self, session, monkeypatch) -> None:
        escrow_routes = _reload_routes()
        release_mod = importlib.import_module("aitbc_chain.rpc.escrow_routes_release")

        @contextlib.contextmanager
        def _broken_scope():
            raise RuntimeError("db down")
            yield  # pragma: no cover

        monkeypatch.setattr(escrow_routes, "session_scope", _broken_scope)
        plan = release_mod._release_leg_plan(JOB, Decimal("0.5"))
        assert plan is None


class _DriveState:
    def __init__(self) -> None:
        self.record = SimpleNamespace(
            job_id=JOB,
            contract_id="c1",
            status="locked",
            protected=False,
            released_at=None,
            refunded_at=None,
            released_amount=None,
            refunded_amount=None,
            amount=LOCKED,
            release_tx_hash=None,
            refund_tx_hash=None,
            job_tx_hash=None,
            energy_settlement_asset=None,
            energy_settlement_unit_scale=None,
            energy_fee_basis_points=None,
            energy_provider_credit_units=None,
            energy_net_floor_units=None,
            billed_legs=None,
        )
        self.contract = SimpleNamespace(
            milestones=[{"amount": "0.5"}],
            state=None,
            released_amount=Decimal("0"),
            client_address="0x" + "66" * 20,
            agent_address="0x" + "77" * 20,
            fee_rate=Decimal("0.025"),
        )


def _drive_mocks(escrow_routes, state: _DriveState, seal_state: str, leg_plan=None):
    mgr = MagicMock()
    mgr.escrow_contracts = {"c1": state.contract}
    mgr.release_payment = AsyncMock(return_value=(True, "ok"))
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
        patch.object(escrow_routes, "backfill_settlement_legs", MagicMock(return_value=False)),
        patch.object(escrow_routes, "_find_contract_id", new_callable=AsyncMock, return_value="c1"),
        patch.object(escrow_routes, "_ensure_lock_sealed", new_callable=AsyncMock),
        patch.object(escrow_routes, "_refuse_v2_lock", new_callable=AsyncMock),
        patch.object(escrow_routes, "_submit_payment_tx", new_callable=AsyncMock, return_value="0xnewleg"),
        patch.object(escrow_routes, "_find_existing_release", new_callable=AsyncMock, return_value=None),
        patch.object(escrow_routes, "_settlement_tx_seal_state", new_callable=AsyncMock, return_value=seal_state),
        patch.object(escrow_routes, "_submit_receipt_claim_tx", new_callable=AsyncMock, return_value=None),
        # #5111: the cross-leg probe is outside-world — these drives carry no
        # pending counter-leg (a real probe hit would mask the seal-gate paths).
        patch.object(escrow_routes, "_find_pending_escrow_tx", new_callable=AsyncMock, return_value=None),
    ]
    if leg_plan is not None:
        release_mod = importlib.import_module("aitbc_chain.rpc.escrow_routes_release")
        mocks.append(patch.object(release_mod, "_release_leg_plan", return_value=leg_plan))
    return mocks, mgr


class TestSealGatedMarking:
    async def _run(self, monkeypatch, seal_state, leg_plan=None):
        monkeypatch.setenv("ESCROW_RELEASE_PRIVATE_KEY", "0x" + "22" * 32)
        monkeypatch.setenv("HUB_RPC_URL", "http://localhost:8202")
        monkeypatch.setenv("CHAIN_ID", CHAIN)
        escrow_routes = _reload_routes()
        state = _DriveState()
        mocks, mgr = _drive_mocks(escrow_routes, state, seal_state, leg_plan)
        with contextlib.ExitStack() as stack:
            for m in mocks:
                stack.enter_context(m)
            response = SimpleNamespace(status_code=200)
            try:
                result = await escrow_routes.release_escrow(JOB, {}, response)
                outcome = ("result", result, response.status_code)
            except HTTPException as e:
                outcome = ("http", e.status_code)
        return outcome, state, mgr

    @pytest.mark.asyncio
    async def test_pending_leg_answers_202_inflight_and_marks_nothing(self, monkeypatch) -> None:
        # #4491: an admitted-but-unsealed leg is not a rejection — the caller
        # gets 202 + the inflight payload carrying the tx hash, nothing marks.
        outcome, state, _mgr = await self._run(monkeypatch, "pending")
        assert outcome[0] == "result"
        result, status = outcome[1], outcome[2]
        assert status == 202
        assert result["inflight"] is True
        assert result["success"] is False
        assert result["tx_hash"] == "0xnewleg"
        assert result["settlement_status"] == "inflight"
        # a consumer that predates the inflight contract must fail safe: the
        # payload must not look like a settled release
        assert result["released_amount"] == "0"
        assert result["released_at"] is None
        assert state.record.released_at is None
        assert state.record.status == "locked"
        assert state.record.release_tx_hash is None

    @pytest.mark.asyncio
    async def test_rejected_leg_rolls_back_unmarked(self, monkeypatch) -> None:
        outcome, state, mgr = await self._run(monkeypatch, "rejected")
        assert outcome[0] == "result"
        assert outcome[1]["settlement_status"] == "unsettled"
        assert state.record.released_at is None
        assert state.record.release_tx_hash is None
        mgr.evict_contract.assert_called_once_with("c1")

    @pytest.mark.asyncio
    async def test_sealed_leg_marks_row(self, monkeypatch) -> None:
        outcome, state, _mgr = await self._run(monkeypatch, "sealed")
        assert outcome[0] == "result"
        assert outcome[1]["tx_hash"] == "0xnewleg"
        assert state.record.released_at is not None
        assert state.record.status == "released"
        assert state.record.release_tx_hash == "0xnewleg"

    @pytest.mark.asyncio
    async def test_fully_settled_adopts_sealed_hash_without_submitting(self, monkeypatch) -> None:
        # Provider entitlement already covered by a sealed leg: no new tx,
        # the row marks the *sealed* hash — never a fresh cumulative one.
        from aitbc_chain.rpc.escrow_routes_release import _ReleaseLegPlan

        plan = _ReleaseLegPlan(leg_amount=Decimal(0), sealed_release_hash="0xsealedprior", cumulative_units=PAID)
        outcome, state, _mgr = await self._run(monkeypatch, "sealed", leg_plan=plan)
        assert outcome[0] == "result"
        assert outcome[1]["tx_hash"] == "0xsealedprior"
        assert state.record.release_tx_hash == "0xsealedprior"

    @pytest.mark.asyncio
    async def test_probe_failure_is_503_not_a_mark(self, monkeypatch) -> None:
        outcome, state, _mgr = await self._run(monkeypatch, "unknown")
        assert outcome == ("http", 503)
        assert state.record.released_at is None
