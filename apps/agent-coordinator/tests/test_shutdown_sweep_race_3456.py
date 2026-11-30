"""#3456: shutdown must not let a sweep thread refund against a dead client.

The expire sweep runs in a ``to_thread`` worker that survives task
cancellation. Before the fix, shutdown closed and cleared
``state.escrow_rpc`` while a pass could still be mid-flight: the refund
submitter re-read the global, got ``None``, and ``expire_stale`` recorded
REFUNDED with no chain tx while the on-chain lock stayed live.

Pins:
- ``_escrow_sweep_pass`` captures the client once; with ``escrow_rpc=None``
  every ``tx_hash_lock`` row is deferred (stays LOCKED) while bookkeeping
  rows still refund locally.
- ``_escrow_refund_submitter`` binds the passed snapshot, not ``state``.
- sweep entry points register their worker thread; shutdown joins the set
  before ``escrow_rpc.close()``.
"""

from __future__ import annotations

import inspect
import threading
import time
from unittest.mock import MagicMock

import pytest

import agent_app.lifespan as lifespan_mod
import agent_app.state as state_mod
from agent_app.config import settings
from aitbc.crypto.payment_escrow import EscrowStatus, PaymentEscrow


def _escrow_with_expired(task_id: str, *, on_chain: bool, esc: PaymentEscrow | None = None) -> tuple[PaymentEscrow, object]:
    esc = esc if esc is not None else PaymentEscrow()
    entry = esc.create_escrow(task_id=task_id, chain_id="c", requester="buyer", agent="agent", amount=5, timeout=0.01)
    esc.lock(entry.escrow_id, submitter=(lambda c, f, t, a: "0xlocktx") if on_chain else None)
    time.sleep(0.02)
    return esc, entry


@pytest.fixture(autouse=True)
def _no_attestation_pass(monkeypatch):
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", False)
    monkeypatch.setattr(state_mod, "escrow_rpc", None)


class TestSweepDefersOnChainRowsWithoutClient:
    def test_onchain_row_stays_locked_when_rpc_absent(self, monkeypatch):
        """The headline bug: REFUNDED-with-no-tx must be impossible."""
        esc = PaymentEscrow()
        _esc, onchain = _escrow_with_expired("t-onchain", on_chain=True, esc=esc)
        _esc, offchain = _escrow_with_expired("t-book", on_chain=False, esc=esc)

        expired, _released = lifespan_mod._escrow_sweep_pass(esc)

        assert onchain.status == EscrowStatus.LOCKED
        assert onchain.tx_hash_refund is None
        assert offchain.status == EscrowStatus.REFUNDED  # bookkeeping refund still works
        assert {e.task_id for e in expired} == {"t-book"}

    def test_submitter_binds_pass_snapshot_not_state(self, monkeypatch):
        """state.escrow_rpc=None mid-pass must not turn an on-chain refund
        into a local-only one — the captured client is what counts."""
        esc, entry = _escrow_with_expired("t-onchain", on_chain=True)
        fake_rpc = MagicMock(name="captured-client")
        monkeypatch.setattr(
            "agent_app.services.chain_escrow.make_refund_submitter",
            lambda rpc, task_id, **kw: (
                lambda c, f, t, a: "0xrefund" if rpc is fake_rpc else (_ for _ in ()).throw(AssertionError("wrong client"))
            ),
        )

        # Simulate the pass having captured fake_rpc while state is already cleared.
        submitter = lifespan_mod._escrow_refund_submitter(entry, fake_rpc)
        assert submitter is not None
        assert submitter("c", "f", "t", 1) == "0xrefund"

        # And the factory the pass installs refuses on-chain rows w/o client.
        factory = lifespan_mod._refund_submitter_factory(None)
        assert factory(entry) is None


class TestSweepThreadTracking:
    def test_decorator_registers_worker_thread(self):
        seen = {}

        @lifespan_mod._sweep_thread
        def probe() -> None:
            seen["registered"] = threading.current_thread() in lifespan_mod._SWEEP_THREADS

        probe()
        assert seen["registered"] is True
        assert threading.current_thread() not in lifespan_mod._SWEEP_THREADS

    def test_join_returns_promptly_when_idle(self):
        lifespan_mod._join_sweep_threads(timeout=0.5)

    def test_join_bounds_wait_for_runaway_thread(self):
        release = threading.Event()

        def runaway() -> None:
            release.wait(30)

        t = threading.Thread(target=runaway, daemon=True)
        t.start()
        lifespan_mod._SWEEP_THREADS.add(t)
        try:
            start = time.monotonic()
            lifespan_mod._join_sweep_threads(timeout=0.2)
            assert time.monotonic() - start < 5
        finally:
            release.set()
            lifespan_mod._SWEEP_THREADS.discard(t)

    def test_shutdown_joins_before_client_close(self):
        src = inspect.getsource(lifespan_mod)
        join_at = src.index("_join_sweep_threads()")
        close_at = src.index("state.escrow_rpc.close()")
        assert join_at < close_at

    def test_attestation_pass_accepts_pass_client(self, monkeypatch):
        """The sweep hands its snapshot to the attestation pass — a cleared
        state.escrow_rpc mid-shutdown cannot resurrect a second client read."""
        esc = PaymentEscrow()
        entry = esc.create_escrow(task_id="t", chain_id="c", requester="b", agent="p", amount=1, timeout=60)
        esc.lock(entry.escrow_id)
        entry.tx_hash_lock = "0x" + "11" * 32

        calls = []

        class _Rpc:
            def transaction_probe(self, tx_hash, chain_id=None):
                calls.append(tx_hash)
                return {"status": "confirmed", "block_height": 5, "transaction_id": 1}

        monkeypatch.setattr(state_mod, "escrow_rpc", None)  # state cleared…
        monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
        monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)
        monkeypatch.setattr("agent_app.services.attestation.find_sealed_attestation", lambda *a, **k: None)
        # …but the pass's captured client still answers the probe.
        lifespan_mod._attestation_release_pass(esc, client=_Rpc())
        assert calls == [entry.tx_hash_lock]
