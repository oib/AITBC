"""#3381 pins: the on-chain escrow id is the caller-chosen ``task_id`` and
every chain path (create-duplicate, orphan adopt/refund, expire, fail,
release) addresses ``/rpc/escrow/{task_id}``. Before this row any
authenticated principal could point a row at a FOREIGN escrow — a market
``job_*`` or coordinator-api ``sw_job_*`` record — and have the hub refund
or release it. The fix has three arms, all pinned here:

1. Namespace: payment-carrying submissions must use ``atask_…`` ids so the
   rail can never address another service's escrow.
2. Record binding: every settle submitter point-reads the chain record and
   refuses when buyer/provider/amount/lock do not match the local row.
3. Sweep binding: the orphan and terminal-settle sweepers skip (and flag)
   foreign records instead of adopting, refunding, or demoting onto them.
"""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_app.config import settings  # noqa: E402
from agent_app.models import TaskPayment, TaskSubmission  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.routers.tasks import _resolve_task_id  # noqa: E402
from agent_app.services.chain_escrow import (  # noqa: E402
    ChainEscrowClient,
    EscrowRPCError,
    make_lock_submitter,
    make_refund_submitter,
    make_release_submitter,
    record_matches_entry,
)
from agent_app.services.orphan_escrow_sweeper import OrphanedTaskEscrowSweeper  # noqa: E402
from agent_app.services.terminal_settle_sweeper import TerminalSettleSweeper  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402
from aitbc.utils.units import units_to_ait  # noqa: E402

CHAIN_ID = "ait-test-chain"
TASK_ID = "atask_3381_binding"
LOCK_TX = "0x" + "cd" * 32


def _payment(**overrides) -> TaskPayment:
    kwargs = {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100}
    kwargs.update(overrides)
    return TaskPayment(**kwargs)


def _submission(task_id, payment=True) -> TaskSubmission:
    return TaskSubmission(
        task_data={"task_id": task_id} if task_id is not None else {},
        payment=_payment() if payment else None,
    )


def _entry(escrow: PaymentEscrow, task_id: str = TASK_ID, agent: str = "0xAgent", amount: int = 100):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester="0xBuyer",
        agent=agent,
        amount=amount,
        fee=0,
    )
    entry.tx_hash_lock = LOCK_TX
    return entry


def _record(task_id: str = TASK_ID, **overrides) -> dict:
    record = {
        "job_id": task_id,
        "contract_id": "contract-1",
        "state": "funded",
        "status": "locked",
        "buyer": "0xBuyer",
        "provider": "0xAgent",
        "amount": str(units_to_ait(100)),
        "released_amount": "0",
        "lock_tx_hash": LOCK_TX,
        "created_at": "2026-11-27T00:00:00+00:00",
    }
    record.update(overrides)
    return record


class _StubClient:
    """ChainEscrowClient stand-in: scripted record + call recorder."""

    def __init__(self, record=None, create_result=None):
        self.record = record
        self.create_result = create_result or {"lock_tx_hash": "0x" + "aa" * 32}
        self.calls: list[tuple] = []

    def get_escrow_record(self, job_id):
        self.calls.append(("get_escrow_record", job_id))
        return self.record

    def create(self, **kwargs):
        self.calls.append(("create", kwargs))
        return dict(self.create_result)

    def release(self, *args, **kwargs):
        self.calls.append(("release", args, kwargs))
        return {"tx_hash": "0x" + "bb" * 32}

    def refund(self, *args, **kwargs):
        self.calls.append(("refund", args, kwargs))
        return "0x" + "ef" * 32


# --------------------------------------------------------------------------- #
# Arm 1 — namespace validation
# --------------------------------------------------------------------------- #


class TestTaskIdNamespace:
    def test_payment_submit_rejects_foreign_namespace(self):
        """A payment task_id outside atask_ could address a market/coordinator
        escrow on the shared chain — refused before any escrow work."""
        for bad in ["job_123", "sw_job_9", "t-free", "ATASK_x", "atask_", "atask_bad-id", "x" * 200]:
            with pytest.raises(Exception) as ei:
                _resolve_task_id(_submission(bad))
            assert getattr(ei.value, "status_code", None) == 400, bad

    def test_payment_submit_accepts_atask_ids(self):
        assert _resolve_task_id(_submission("atask_abc-123_X".replace("-", "_"))) == "atask_abc_123_X"
        assert _resolve_task_id(_submission("atask_" + "a" * 64)) == "atask_" + "a" * 64

    def test_payment_submit_defaults_to_atask_namespace(self):
        tid = _resolve_task_id(_submission(None))
        assert tid.startswith("atask_")

    def test_non_payment_keeps_free_form_id(self):
        """Bookkeeping tasks never touch the escrow rail — no namespace gate."""
        assert _resolve_task_id(_submission("job_market_1", payment=False)) == "job_market_1"

    def test_route_level_400_on_foreign_id(self, monkeypatch):
        fake_state = MagicMock()
        fake_state.task_distributor = MagicMock()
        fake_state.task_distributor.submit_task = AsyncMock()
        fake_state.payment_escrow = PaymentEscrow()
        fake_state.escrow_rpc = None
        app = FastAPI()
        app.include_router(tasks_router.router, prefix="/v1")
        monkeypatch.setattr(tasks_router, "state", fake_state)
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
        client = TestClient(app)

        resp = client.post(
            "/v1/tasks/submit",
            json={
                "task_data": {"task_id": "sw_job_foreign"},
                "payment": {"requester": "0xBuyer", "agent": "0xAgent", "amount": 100},
            },
        )
        assert resp.status_code == 400
        assert "atask_" in resp.json()["detail"]
        fake_state.task_distributor.submit_task.assert_not_called()


# --------------------------------------------------------------------------- #
# Arm 2 — record↔row binding
# --------------------------------------------------------------------------- #


class TestRecordMatchesEntry:
    def test_matching_record_binds(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        assert record_matches_entry(_record(), entry) is True

    def test_foreign_parties_do_not_bind(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        assert record_matches_entry(_record(buyer="0xOther"), entry) is False
        assert record_matches_entry(_record(provider="0xOther"), entry) is False
        # case-insensitive address compare still binds
        assert record_matches_entry(_record(buyer="0XBUYER"), entry) is True

    def test_foreign_amount_does_not_bind(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow, amount=100)
        assert record_matches_entry(_record(amount=str(units_to_ait(50))), entry) is False
        assert record_matches_entry(_record(amount="not-a-number"), entry) is False

    def test_foreign_lock_hash_does_not_bind(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        assert record_matches_entry(_record(lock_tx_hash="0x" + "99" * 32), entry) is False

    def test_no_record_is_not_a_match(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        assert record_matches_entry(None, entry) is False
        assert record_matches_entry("garbage", entry) is False


class _BindingClient(_StubClient):
    pass


class TestSettleSubmitterBinding:
    """Release/refund submitters must refuse a foreign chain record BEFORE
    the settle POST leaves the process."""

    def test_release_refuses_foreign_record(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(record=_record(buyer="0xAttacker"))
        submitter = make_release_submitter(client, TASK_ID, entry=entry)
        with pytest.raises(EscrowRPCError, match="foreign escrow"):
            submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)
        assert not any(c[0] == "release" for c in client.calls)

    def test_release_proceeds_on_matching_record(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(record=_record())
        submitter = make_release_submitter(client, TASK_ID, entry=entry)
        tx = submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)
        assert tx == "0x" + "bb" * 32
        assert any(c[0] == "release" for c in client.calls)

    def test_release_proceeds_when_no_record(self):
        """No chain record → nothing foreign to act on; the chain's own
        state machine answers the POST."""
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(record=None)
        submitter = make_release_submitter(client, TASK_ID, entry=entry)
        assert submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)
        assert any(c[0] == "release" for c in client.calls)

    def test_refund_refuses_foreign_record(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(record=_record(amount=str(units_to_ait(1))))
        submitter = make_refund_submitter(client, TASK_ID, reason="expired", entry=entry)
        with pytest.raises(EscrowRPCError, match="foreign escrow"):
            submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)
        assert not any(c[0] == "refund" for c in client.calls)

    def test_unbound_submitter_still_works_for_legacy_callers(self):
        """entry=None keeps the pre-#3381 behaviour for callers that have no
        local row to bind against."""
        client = _StubClient(record=_record(buyer="0xAttacker"))
        submitter = make_release_submitter(client, TASK_ID)
        assert submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)
        assert any(c[0] == "release" for c in client.calls)


class TestLockDuplicateBinding:
    """The chain's idempotent create path skips lock-material verification —
    a ``duplicate: True`` answer is only ours when it returns the lock hash
    the row already recorded."""

    def test_duplicate_with_recorded_hash_is_adopted(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(create_result={"duplicate": True, "lock_tx_hash": LOCK_TX})
        submitter = make_lock_submitter(client, TASK_ID, None, None, expected_lock_hash=entry.tx_hash_lock)
        assert submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100) == LOCK_TX

    def test_duplicate_with_foreign_hash_refused(self):
        escrow = PaymentEscrow()
        entry = _entry(escrow)
        client = _StubClient(create_result={"duplicate": True, "lock_tx_hash": "0x" + "99" * 32})
        submitter = make_lock_submitter(client, TASK_ID, None, None, expected_lock_hash=entry.tx_hash_lock)
        with pytest.raises(EscrowRPCError, match="foreign escrow"):
            submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)

    def test_duplicate_without_expected_hash_refused(self):
        client = _StubClient(create_result={"duplicate": True, "lock_tx_hash": LOCK_TX})
        submitter = make_lock_submitter(client, TASK_ID, None, None)
        with pytest.raises(EscrowRPCError, match="foreign escrow"):
            submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100)

    def test_fresh_create_returns_lock_hash(self):
        client = _StubClient(create_result={"lock_tx_hash": "0x" + "77" * 32})
        submitter = make_lock_submitter(client, TASK_ID, {"type": "ESCROW_LOCK"}, "0xsig")
        assert submitter(CHAIN_ID, "0xBuyer", "0xAgent", 100) == "0x" + "77" * 32


# --------------------------------------------------------------------------- #
# Arm 3 — sweeper binding
# --------------------------------------------------------------------------- #


class _SweepChainHandler:
    """MockTransport handler: scripted ``/rpc/escrow/{job}`` record + call log."""

    def __init__(self, record):
        self.record = record
        self.posts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/rpc/escrow/"):
            if self.record is None:
                return httpx.Response(404, json={"detail": "not found"}, request=request)
            return httpx.Response(200, json=self.record, request=request)
        if request.method == "POST":
            self.posts.append(path)
            return httpx.Response(200, json={"success": True, "tx_hash": "0x" + "ef" * 32}, request=request)
        return httpx.Response(404, json={"detail": "unrouted"}, request=request)


def _sweep_client(handler) -> ChainEscrowClient:
    return ChainEscrowClient(
        "http://rpc.test",
        api_key="api-key",
        settlement_api_key="test-settlement-key",
        transport=httpx.MockTransport(handler),
    )


class TestOrphanSweeperForeignRecord:
    def _pending_entry(self, escrow: PaymentEscrow):
        entry = escrow.create_escrow(
            task_id=TASK_ID,
            chain_id=CHAIN_ID,
            requester="0xBuyer",
            agent="0xAgent",
            amount=100,
            fee=1,
        )
        entry.created_at = time.time() - 10_000.0
        return entry

    def test_foreign_record_skipped_flagged_and_never_refunded(self):
        """The headline #3381 repro: a stranded-looking record under our
        task_id that names a DIFFERENT buyer must not be refunded — the
        orphan sweep flags it for operator review instead."""
        escrow = PaymentEscrow()
        entry = self._pending_entry(escrow)
        handler = _SweepChainHandler(_record(buyer="0xVictimBuyer", provider="0xVictimProvider"))
        sweeper = OrphanedTaskEscrowSweeper(
            payment_escrow=escrow,
            escrow_rpc=_sweep_client(handler),
            load_balancer=MagicMock(get_assignment=MagicMock(return_value=None)),
            grace_seconds=900.0,
            batch_size=25,
        )

        counts = sweeper.run_once()

        assert counts["refunded"] == 0
        assert counts["adopted"] == 0
        assert handler.posts == []  # no refund/adopt POST ever left
        refreshed = escrow.get_escrow(entry.escrow_id)
        assert refreshed.status == EscrowStatus.PENDING  # untouched
        assert refreshed.metadata.get("foreign_escrow_suspect") is True
        assert refreshed.metadata["foreign_escrow_record"]["buyer"] == "0xVictimBuyer"

    def test_matching_record_still_refunded(self):
        """Guard against over-blocking: a record that DOES bind proceeds."""
        escrow = PaymentEscrow()
        self._pending_entry(escrow)
        handler = _SweepChainHandler(_record())
        sweeper = OrphanedTaskEscrowSweeper(
            payment_escrow=escrow,
            escrow_rpc=_sweep_client(handler),
            load_balancer=MagicMock(get_assignment=MagicMock(return_value=None)),
            grace_seconds=900.0,
            batch_size=25,
        )

        counts = sweeper.run_once()

        assert counts["refunded"] == 1
        assert len(handler.posts) == 1


class TestTerminalSettleForeignRecord:
    def test_foreign_live_lock_blocks_demote(self):
        """A terminal row whose task_id now carries a FOREIGN live lock must
        not demote to LOCKED — that would hand the expire sweep a refund
        target naming someone else's escrow."""
        escrow = PaymentEscrow()
        entry = escrow.create_escrow(
            task_id=TASK_ID,
            chain_id=CHAIN_ID,
            requester="0xBuyer",
            agent="0xAgent",
            amount=100,
            fee=1,
        )
        escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
        # Bookkeeping-only settle: terminal status, no settle hash recorded —
        # the sweeper falls back to the chain escrow record (#3026 path).
        escrow.release(entry.escrow_id)
        entry = escrow.get_escrow(entry.escrow_id)
        entry.created_at = time.time() - 10_000.0
        entry.released_at = time.time() - 10_000.0

        # Chain: settle tx absent (404) AND escrow record live but FOREIGN.
        handler = _SweepChainHandler(_record(buyer="0xOther", provider="0xOther", amount=str(units_to_ait(999))))
        sweeper = TerminalSettleSweeper(
            payment_escrow=escrow,
            escrow_rpc=_sweep_client(handler),
            grace_seconds=900.0,
            batch_size=25,
        )

        counts = sweeper.run_once()

        assert counts["demoted"] == 0
        refreshed = escrow.get_escrow(entry.escrow_id)
        assert refreshed.status == EscrowStatus.RELEASED  # not demoted


# --------------------------------------------------------------------------- #
# Arm 4 — unsigned settle on a chain-locked row
# --------------------------------------------------------------------------- #


class TestEmptyAgentChainLockGuard:
    @pytest.mark.asyncio
    async def test_chain_locked_empty_agent_complete_refused(self):
        """An escrow carrying a real on-chain lock holds buyer funds — the
        bookkeeping-only unsigned path must not apply to it."""
        from agent_app.routers.tasks import _require_provider_signature

        entry = SimpleNamespace(agent="", tx_hash_lock=LOCK_TX, contract_id="contract-1")
        with pytest.raises(Exception) as ei:
            await _require_provider_signature(entry, "complete", TASK_ID, {})
        assert getattr(ei.value, "status_code", None) == 403

    @pytest.mark.asyncio
    async def test_bookkeeping_empty_agent_still_allowed(self):
        from agent_app.routers.tasks import _require_provider_signature

        entry = SimpleNamespace(agent="", tx_hash_lock=None, contract_id=None)
        await _require_provider_signature(entry, "complete", TASK_ID, {})  # no raise
