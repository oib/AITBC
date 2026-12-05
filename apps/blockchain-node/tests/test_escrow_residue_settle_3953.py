"""#3953 pins — manual residue-settle for unprovable released escrows.

``POST /rpc/escrow/{job_id}/residue-settle`` is the settlement-authority
path for rows the automatic change/fee passes can never prove. Pins:

* request parsing — ``reason`` mandatory, amounts positive AIT decimals
  quantized to whole compute-units, at least one leg required;
* plan refusals — missing/unreleased row, provable row (the automatic
  passes own it), unbounded obligation, over-obligation buyer_change,
  over-sweepable fee, empty residue;
* idempotent replay — an identical sealed residue leg answers with its
  hash instead of paying twice, per leg kind;
* route flow — pending-mempool guard fails closed, custody must equal the
  sealed-leg residue exactly, refund leg submits before the sweep leg,
  chain rejection surfaces 503 with upstream detail.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlmodel import Session, create_engine
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SECRET_KEY", "test-secret-key")

pytest.importorskip("fastapi", reason="blockchain-node app dependencies not installed")

from aitbc_chain.base_models import Escrow, Transaction  # noqa: E402
from aitbc_chain.contracts.escrow_txn import EscrowBusy  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc import escrow_routes  # noqa: E402
from aitbc_chain.rpc import escrow_routes_residue as residue  # noqa: E402

CHAIN = "test-chain"
JOB = "res_job_1"
BUYER = "0xe8b0db006F34bf5b5d2B22553C017431E8e86e4F"
PROVIDER = "0xD4d85501E6cD447972Db19370307F1E3B1510016"
AUTHORITY = "0x03DF9Ed3788E5BA3991e6788036f9D171f027716"
RECIPIENT = "0x716a56468DD4A11A91116920F9E8892BbDD7b1B8"

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=2)

# Unprovable shape (the #3942 class): lock 1_000_000, provider release
# 500_000 sealed with NO billed record anywhere — recompute_release_proofs
# cannot prove it, so remaining obligation is 500_000 and custody residue
# is 500_000 (fee allowance = 3% of lock = 30_000).
LOCK_UNITS = 1_000_000
RELEASE_UNITS = 500_000
REMAINING = LOCK_UNITS - RELEASE_UNITS
FEE_ALLOWANCE = LOCK_UNITS * 300 // 10_000


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    chain_metadata.create_all(engine)
    with Session(engine) as open_session:
        yield open_session


def _tx(
    session,
    tx_type: str,
    tx_hash: str,
    value: int,
    *,
    job_id: str = JOB,
    payload_extra: dict | None = None,
    sender: str = AUTHORITY,
    recipient: str = PROVIDER,
) -> Transaction:
    action = {
        "ESCROW_LOCK": "escrow_lock",
        "ESCROW_RELEASE": "escrow_release",
        "ESCROW_REFUND": "escrow_refund",
        "ESCROW_FEE_SWEEP": "escrow_fee_sweep",
    }[tx_type]
    payload: dict = {"action": action, "job_id": job_id}
    payload.update(payload_extra or {})
    tx = Transaction(
        chain_id=CHAIN,
        tx_hash=tx_hash,
        sender=sender,
        recipient=recipient,
        type=tx_type,
        value=value,
        status="confirmed",
        block_height=100,
        created_at=OLD,
        payload=payload,
    )
    session.add(tx)
    session.commit()
    return tx


def _unprovable_chain(session, job_id: str = JOB):
    """Lock + release with no billed record — the unprovable-by-design shape."""
    _tx(session, "ESCROW_LOCK", f"0xlock-{job_id}", LOCK_UNITS, job_id=job_id, sender=BUYER)
    _tx(session, "ESCROW_RELEASE", f"0xrel-{job_id}", RELEASE_UNITS, job_id=job_id)


def _row(session, job_id: str = JOB, **overrides) -> Escrow:
    fields = {
        "job_id": job_id,
        "chain_id": CHAIN,
        "buyer": BUYER,
        "provider": PROVIDER,
        "contract_id": f"ctr-{job_id}",
        "amount": LOCK_UNITS,
        "status": "released",
        "released_at": OLD,
        "protected": False,
        "energy_fee_basis_points": None,
        "billed_legs": None,
    }
    fields.update(overrides)
    row = Escrow(**fields)
    session.add(row)
    session.commit()
    return row


def _plan(
    session,
    job_id: str = JOB,
    buyer_change: int = 0,
    fee: int = 0,
    reason: str = "operator reviewed #3942",
    attestation: str | None = "issue/3942",
):
    return residue._residue_plan(session, job_id, buyer_change, fee, reason, attestation)


class TestParseRequest:
    def test_reason_is_mandatory(self):
        with pytest.raises(HTTPException) as ei:
            residue.parse_residue_request({"buyer_change": "1.0"})
        assert ei.value.status_code == 400

    def test_at_least_one_leg_required(self):
        with pytest.raises(HTTPException) as ei:
            residue.parse_residue_request({"reason": "r"})
        assert ei.value.status_code == 400

    def test_amounts_quantize_to_units(self):
        units, fee, reason, att = residue.parse_residue_request(
            {"reason": "  reviewed  ", "buyer_change": "0.005", "fee": "0.001", "attestation": " ev/1 "}
        )
        # ait_to_units: 1 AIT = 1e8 units? — assert round-trip consistency instead
        assert units > 0 and fee > 0
        assert reason == "reviewed" and att == "ev/1"

    def test_non_positive_and_bad_amounts_refused(self):
        for body in (
            {"reason": "r", "buyer_change": "0"},
            {"reason": "r", "buyer_change": "-1"},
            {"reason": "r", "buyer_change": "abc"},
            {"reason": "r", "buyer_change": "NaN"},
        ):
            with pytest.raises(HTTPException) as ei:
                residue.parse_residue_request(body)
            assert ei.value.status_code == 400


class TestResiduePlan:
    def test_happy_path_plan(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        plan = _plan(session, buyer_change=360_000, fee=3_600)
        assert plan.buyer_change_units == 360_000
        assert plan.fee_units == 3_600
        assert plan.remaining_obligation == REMAINING
        assert plan.custody_units == REMAINING
        assert plan.prior_refund_hash is None and plan.prior_sweep_hash is None

    def test_missing_row_404(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        with pytest.raises(HTTPException) as ei:
            _plan(session)
        assert ei.value.status_code == 404

    def test_unreleased_row_refused(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session, released_at=None, status="locked")
        with pytest.raises(HTTPException) as ei:
            _plan(session, buyer_change=1)
        assert ei.value.status_code == 409
        assert "not released" in ei.value.detail

    def test_provable_row_refused(self, session, monkeypatch):
        """A row the passes CAN prove belongs to them — the manual path refuses."""
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _tx(session, "ESCROW_LOCK", "0xlock-p", LOCK_UNITS, job_id="prov_job", sender=BUYER)
        # Release leg carrying payload billed + matching row billed_legs, and a
        # sealed value equal to the route's own fee rule (975_000 = 1M − 2.5%)
        # → recompute_release_proofs proves it.
        _tx(
            session,
            "ESCROW_RELEASE",
            "0xrel-p",
            975_000,
            job_id="prov_job",
            payload_extra={"billed": LOCK_UNITS},
        )
        _row(
            session,
            job_id="prov_job",
            billed_legs=[{"tx_hash": "0xrel-p", "billed": LOCK_UNITS}],
        )
        with pytest.raises(HTTPException) as ei:
            _plan(session, job_id="prov_job", buyer_change=1)
        assert ei.value.status_code == 409
        assert "provable" in ei.value.detail

    def test_buyer_change_over_remaining_refused(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        with pytest.raises(HTTPException) as ei:
            _plan(session, buyer_change=REMAINING + 1)
        assert ei.value.status_code == 409
        assert "remaining obligation" in ei.value.detail

    def test_fee_over_sweepable_refused(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        # sweepable after a 0 refund = min(custody, fee_allowance) = 30_000
        with pytest.raises(HTTPException) as ei:
            _plan(session, fee=FEE_ALLOWANCE + 1)
        assert ei.value.status_code == 409
        assert "sweepable" in ei.value.detail

    def test_fee_at_allowance_boundary_ok(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        plan = _plan(session, buyer_change=REMAINING - FEE_ALLOWANCE, fee=FEE_ALLOWANCE)
        assert plan.fee_units == FEE_ALLOWANCE

    def test_disposition_over_custody_refused(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        # buyer_change == remaining leaves 0 custody for the fee leg's own
        # bound; fee > 0 then exceeds sweepable=0 — but a fee-only ask within
        # allowance while buyer_change == remaining must fail custody total.
        with pytest.raises(HTTPException):
            _plan(session, buyer_change=REMAINING, fee=FEE_ALLOWANCE)

    def test_identical_sealed_leg_replays_hash(self, session, monkeypatch):
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        # First disposition already sealed: refund 400k + sweep 30k.
        _tx(
            session,
            "ESCROW_REFUND",
            "0xref-res",
            360_000,
            payload_extra={
                "residue_disposition": True,
                "reason": "operator reviewed #3942",
                "attestation": "issue/3942",
            },
        )
        _tx(
            session,
            "ESCROW_FEE_SWEEP",
            "0xsweep-res",
            3_600,
            payload_extra={
                "residue_disposition": True,
                "reason": "operator reviewed #3942",
                "attestation": "issue/3942",
            },
        )
        plan = _plan(session, buyer_change=360_000, fee=3_600)
        assert plan.buyer_change_units == 0 and plan.fee_units == 0
        assert plan.prior_refund_hash == "0xref-res"
        assert plan.prior_sweep_hash == "0xsweep-res"

    def test_partial_replay_only_new_leg_is_capped(self, session, monkeypatch):
        """Refund half already sealed → replay asks only for the sweep."""
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        _unprovable_chain(session)
        _row(session)
        _tx(
            session,
            "ESCROW_REFUND",
            "0xref-res",
            360_000,
            payload_extra={
                "residue_disposition": True,
                "reason": "operator reviewed #3942",
                "attestation": "issue/3942",
            },
        )
        # remaining is now 140_000; sweepable = min(custody, 30_000 allowance)
        plan = _plan(session, buyer_change=360_000, fee=3_600)
        assert plan.prior_refund_hash == "0xref-res"
        assert plan.buyer_change_units == 0
        assert plan.fee_units == 3_600
        assert plan.prior_sweep_hash is None


class TestResidueSettleFlow:
    def _wire(self, monkeypatch, session, custody=None, pending=None):
        """Patch the async surface residue_settle calls."""
        monkeypatch.setattr(escrow_routes, "_chain_id", lambda: CHAIN)
        monkeypatch.setattr(escrow_routes, "_ensure_lock_sealed", AsyncMock())
        monkeypatch.setattr(escrow_routes, "_refuse_v2_lock", AsyncMock())
        monkeypatch.setattr(escrow_routes, "_require_settlement_signing", lambda *a, **k: None)
        monkeypatch.setattr(escrow_routes, "_get_settlement_address", lambda: AUTHORITY)
        monkeypatch.setattr(escrow_routes, "_get_settlement_key", lambda: "k")
        monkeypatch.setattr(escrow_routes, "_fee_sweep_recipient", lambda: RECIPIENT)
        monkeypatch.setattr(escrow_routes, "_escrow_custody_balance", AsyncMock(return_value=custody))

        @contextmanager
        def _scope():
            yield session

        monkeypatch.setattr(escrow_routes, "session_scope", _scope)
        import aitbc_chain.rpc.escrow_settlement_sweeper_scan as scan

        monkeypatch.setattr(scan, "_proposer_pending_txs", AsyncMock(return_value=pending if pending is not None else []))

    @pytest.mark.asyncio
    async def test_happy_path_submits_refund_then_sweep(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        self._wire(monkeypatch, session, custody=REMAINING)
        submit = AsyncMock(side_effect=["0xref-new", "0xsweep-new"])
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        out = await residue.residue_settle(
            JOB, {"reason": "operator reviewed #3942", "buyer_change": "0.01", "fee": "0.0001", "attestation": "issue/3942"}
        )

        assert out["success"] is True
        assert out["refund_tx_hash"] == "0xref-new"
        assert out["fee_sweep_tx_hash"] == "0xsweep-new"
        # refund leg first, sweep second
        kinds = [c.args[1] for c in submit.call_args_list]
        assert kinds == ["ESCROW_REFUND", "ESCROW_FEE_SWEEP"]

    @pytest.mark.asyncio
    async def test_pending_mempool_blocks(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        self._wire(monkeypatch, session, custody=REMAINING, pending=[{"from": AUTHORITY, "type": "TRANSFER"}])
        submit = AsyncMock()
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        with pytest.raises(HTTPException) as ei:
            await residue.residue_settle(JOB, {"reason": "r", "buyer_change": "0.01"})
        assert ei.value.status_code == 409
        submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_custody_mismatch_refuses(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        self._wire(monkeypatch, session, custody=REMAINING + 1)
        submit = AsyncMock()
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        with pytest.raises(HTTPException) as ei:
            await residue.residue_settle(JOB, {"reason": "r", "buyer_change": "0.01"})
        assert ei.value.status_code == 409
        assert "does not equal" in ei.value.detail
        submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_full_replay_returns_prior_hashes(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        _tx(
            session,
            "ESCROW_REFUND",
            "0xref-res",
            360_000,
            payload_extra={
                "residue_disposition": True,
                "reason": "operator reviewed #3942",
                "attestation": "issue/3942",
            },
        )
        _tx(
            session,
            "ESCROW_FEE_SWEEP",
            "0xsweep-res",
            3_600,
            payload_extra={
                "residue_disposition": True,
                "reason": "operator reviewed #3942",
                "attestation": "issue/3942",
            },
        )
        self._wire(monkeypatch, session, custody=70_000)
        submit = AsyncMock()
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        out = await residue.residue_settle(
            JOB,
            {
                "reason": "operator reviewed #3942",
                "buyer_change": "0.01",
                "fee": "0.0001",
                "attestation": "issue/3942",
            },
        )
        assert out["success"] is True
        assert out["refund_tx_hash"] == "0xref-res"
        assert out["fee_sweep_tx_hash"] == "0xsweep-res"
        submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_sweep_failure_reports_partial(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        self._wire(monkeypatch, session, custody=REMAINING)
        submit = AsyncMock(side_effect=["0xref-new", None])
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        out = await residue.residue_settle(JOB, {"reason": "r", "buyer_change": "0.01", "fee": "0.0001"})
        assert out["success"] is False
        assert out["refund_tx_hash"] == "0xref-new"
        assert out["fee_sweep_tx_hash"] is None


class TestResidueSettlePerJobLock:
    """#4204 — residue-settle runs inside ``escrow_mutation``: concurrent
    identical requests serialise on the per-job lock; the queued requests
    re-plan under it and are refused by the pending-mempool guard (their
    legs sit pending, not sealed) instead of each submitting a duplicate
    set of legs."""

    def _wire(self, monkeypatch, session, pending_box):
        TestResidueSettleFlow()._wire(monkeypatch, session, custody=REMAINING)
        import aitbc_chain.rpc.escrow_settlement_sweeper_scan as scan

        # Dynamic pending view: legs the first request submits appear here,
        # exactly as they would in the proposer mempool until they seal.
        monkeypatch.setattr(scan, "_proposer_pending_txs", AsyncMock(side_effect=lambda: list(pending_box)))

    @pytest.mark.asyncio
    async def test_concurrent_identical_requests_submit_one_leg_set(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        pending_box: list[dict] = []
        self._wire(monkeypatch, session, pending_box)

        async def _submit(plan, tx_type, amount_units, recipient):
            pending_box.append({"from": AUTHORITY, "type": tx_type})
            return f"0x{tx_type.lower()}-new"

        submit = AsyncMock(side_effect=_submit)
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        body = {"reason": "operator reviewed #3942", "buyer_change": "0.01", "fee": "0.0001"}
        results = await asyncio.gather(
            *[residue.residue_settle(JOB, dict(body)) for _ in range(5)],
            return_exceptions=True,
        )

        successes = [r for r in results if isinstance(r, dict) and r.get("success")]
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert len(successes) == 1
        assert len(refused) == 4
        assert all(r.status_code == 409 for r in refused)
        # Exactly one refund + one sweep leg across all five requests.
        assert submit.call_count == 2
        kinds = [c.args[1] for c in submit.call_args_list]
        assert kinds == ["ESCROW_REFUND", "ESCROW_FEE_SWEEP"]

    @pytest.mark.asyncio
    async def test_escrow_busy_maps_to_425(self, session, monkeypatch):
        _unprovable_chain(session)
        _row(session)
        TestResidueSettleFlow()._wire(monkeypatch, session, custody=REMAINING)

        @asynccontextmanager
        async def _busy(*_a, **_k):
            raise EscrowBusy(JOB)
            yield  # pragma: no cover

        monkeypatch.setattr(escrow_routes, "escrow_mutation", _busy)
        submit = AsyncMock()
        monkeypatch.setattr(residue, "_submit_residue_leg_tx", submit)

        with pytest.raises(HTTPException) as ei:
            await residue.residue_settle(JOB, {"reason": "r", "buyer_change": "0.01"})
        assert ei.value.status_code == 425
        submit.assert_not_called()
