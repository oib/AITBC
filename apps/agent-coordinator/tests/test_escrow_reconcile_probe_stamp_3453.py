"""#3453: sealed escrow legs must stop being re-probed every sweep pass.

``_escrow_sweep_pass`` ran all three reconcile probes against every cached
entry on every pass — a LOCKED/RELEASED/REFUNDED row whose tx was already
confirmed sealed got an RPC round-trip forever, so probe count and memory
grew with every escrow since restart. The fix stamps
``metadata[<leg>_tx_confirmed] = <tx_hash>`` once the chain proves the tx
sealed (same proof bar as ``lock_tx_sealed``) and batch-caps the candidate
list like the terminal-settle sweeper. The stamp stores the hash, so a
replacement attempt (new tx hash) probes again on its own.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

import httpx  # noqa: E402

from agent_app import lifespan, state  # noqa: E402
from agent_app.services import chain_escrow  # noqa: E402
from agent_app.services.chain_escrow import ChainEscrowClient  # noqa: E402

from aitbc.crypto import PaymentEscrow  # noqa: E402
from aitbc.crypto.payment_escrow import EscrowStatus  # noqa: E402

CHAIN_ID = "ait-test-chain"
SEALED = {"status": "confirmed", "block_height": 1234}
REJECTED = {"status": "rejected", "rejected_reason": "bad nonce"}


def _counting_client(payload: dict, counter: dict) -> ChainEscrowClient:
    def handler(request: httpx.Request) -> httpx.Response:
        counter["n"] = counter.get("n", 0) + 1
        return httpx.Response(200, json=payload)

    return ChainEscrowClient("http://rpc.test", transport=httpx.MockTransport(handler))


def _released_entry(escrow: PaymentEscrow, task_id: str):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "aa" * 32)
    escrow.release(entry.escrow_id, submitter=lambda *_a: "0x" + "bb" * 32)
    return entry


def _refunded_entry(escrow: PaymentEscrow, task_id: str):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "aa" * 32)
    escrow.refund(entry.escrow_id, submitter=lambda *_a: "0x" + "cc" * 32)
    return entry


def _locked_entry(escrow: PaymentEscrow, task_id: str):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester="0xBuyer", agent="0xAgent", amount=100, fee=1)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "aa" * 32)
    return entry


class TestSealedLegStopsProbing:
    def test_release_leg_stamps_and_skips(self):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow, "t-rel")
        counter: dict = {}
        client = _counting_client(SEALED, counter)

        assert chain_escrow.reconcile_rejected_release(client, entry, escrow) is False
        assert entry.status == EscrowStatus.RELEASED
        assert entry.metadata["release_tx_confirmed"] == entry.tx_hash_release
        assert counter["n"] == 1

        # Second pass: the stamp short-circuits before any RPC call — even
        # though the transport would now answer "rejected".
        rejected_client = _counting_client(REJECTED, counter)
        assert chain_escrow.reconcile_rejected_release(rejected_client, entry, escrow) is False
        assert counter["n"] == 1
        assert entry.status == EscrowStatus.RELEASED

    def test_new_release_attempt_reprobes(self):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow, "t-rel2")
        client = _counting_client(SEALED, {})
        chain_escrow.reconcile_rejected_release(client, entry, escrow)
        assert entry.metadata["release_tx_confirmed"] == entry.tx_hash_release

        # A replacement settle attempt records a new hash — the old stamp
        # stops matching and the leg is probed again.
        entry.tx_hash_release = "0x" + "dd" * 32
        counter: dict = {}
        rejected_client = _counting_client(REJECTED, counter)
        assert chain_escrow.reconcile_rejected_release(rejected_client, entry, escrow) is True
        assert entry.status == EscrowStatus.LOCKED
        assert counter["n"] == 1

    def test_refund_leg_stamps_and_skips(self):
        escrow = PaymentEscrow()
        entry = _refunded_entry(escrow, "t-ref")
        counter: dict = {}
        client = _counting_client(SEALED, counter)

        assert chain_escrow.reconcile_rejected_refund(client, entry, escrow) is False
        assert entry.metadata["refund_tx_confirmed"] == entry.tx_hash_refund
        assert counter["n"] == 1

        rejected_client = _counting_client(REJECTED, counter)
        assert chain_escrow.reconcile_rejected_refund(rejected_client, entry, escrow) is False
        assert counter["n"] == 1
        assert entry.status == EscrowStatus.REFUNDED

    def test_lock_leg_stamps_and_skips(self):
        escrow = PaymentEscrow()
        entry = _locked_entry(escrow, "t-lock")
        counter: dict = {}
        client = _counting_client(SEALED, counter)

        assert chain_escrow.reconcile_rejected_lock(client, entry, escrow) is False
        assert entry.status == EscrowStatus.LOCKED
        assert entry.metadata["lock_tx_confirmed"] == entry.tx_hash_lock
        assert counter["n"] == 1

        rejected_client = _counting_client(REJECTED, counter)
        assert chain_escrow.reconcile_rejected_lock(rejected_client, entry, escrow) is False
        assert counter["n"] == 1

    def test_unsealed_confirmed_view_does_not_stamp(self):
        """``confirmed`` without a seal height is not proof — keep probing."""
        escrow = PaymentEscrow()
        entry = _released_entry(escrow, "t-unsealed")
        counter: dict = {}
        client = _counting_client({"status": "confirmed"}, counter)

        assert chain_escrow.reconcile_rejected_release(client, entry, escrow) is False
        assert "release_tx_confirmed" not in entry.metadata
        assert chain_escrow.reconcile_rejected_release(client, entry, escrow) is False
        assert counter["n"] == 2


class TestReconcileCandidates:
    def test_stamped_and_ineligible_rows_are_not_candidates(self, monkeypatch):
        monkeypatch.setattr(lifespan, "_escrow_reconcile_cursor", 0)
        escrow = PaymentEscrow()
        released = _released_entry(escrow, "t-c1")
        released.metadata["release_tx_confirmed"] = released.tx_hash_release
        _locked_entry(escrow, "t-c2")
        _refunded_entry(escrow, "t-c3")

        candidates = lifespan._reconcile_candidates(escrow)
        task_ids = {e.task_id for e in candidates}
        assert "t-c1" not in task_ids  # sealed leg — resolved forever
        assert {"t-c2", "t-c3"} <= task_ids

    def test_batch_cap_rotates(self, monkeypatch):
        from agent_app.config import settings

        monkeypatch.setattr(lifespan, "_escrow_reconcile_cursor", 0)
        monkeypatch.setattr(settings, "task_payment_reconcile_batch_size", 2)
        escrow = PaymentEscrow()
        for i in range(5):
            _locked_entry(escrow, f"t-rot-{i}")

        first = lifespan._reconcile_candidates(escrow)
        second = lifespan._reconcile_candidates(escrow)
        assert len(first) == 2 and len(second) == 2
        assert {e.task_id for e in first}.isdisjoint({e.task_id for e in second})


class TestSweepPassStopsProbing:
    def test_second_pass_issues_no_rpc_for_sealed_leg(self, monkeypatch):
        escrow = PaymentEscrow()
        entry = _released_entry(escrow, "t-sweep")
        counter: dict = {}
        monkeypatch.setattr(state, "escrow_rpc", _counting_client(SEALED, counter))

        lifespan._escrow_sweep_pass(escrow)
        assert entry.metadata.get("release_tx_confirmed") == entry.tx_hash_release
        probes_after_first = counter["n"]
        assert probes_after_first >= 1

        lifespan._escrow_sweep_pass(escrow)
        assert counter["n"] == probes_after_first  # zero new probes
