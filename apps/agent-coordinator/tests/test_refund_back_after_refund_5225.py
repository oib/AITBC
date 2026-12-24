"""#5225: after a failed refund and a restart the old release comes back and
pays the provider.

The audit's repro: an operator release is in flight (intent stored, #5103);
the operator changes the decision to a refund; the refund send fails; the
service restarts. Pre-fix the refund direction never reached the store —
the release intent was cleared in memory only, and the refund decision was
written only on success — so the rehydrated row carries the stale release
intent and the operator-release pass pays the provider against the
operator's newest adjudication.

The fix mirrors #5103 exactly: the refund decision — with the release
clearing — is durable BEFORE the send, and the sweep finishes a stored
refund the way it finishes a stored release.

Done when (audit): a test with a failing refund and a restart shows no
release afterwards, and the refund is finished.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402
from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _escrow_sweep_once  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402

CHAIN_ID = "testchain"
BUYER = "0x" + "aa" * 20
PROVIDER = "0x" + "bb" * 20
LOCK_TX = "0x" + "11" * 32

INFLIGHT_PAYLOAD = {"inflight": True, "tx_hash": "0x" + "ab" * 32}
SUCCESS_PAYLOAD = {"tx_hash": "0x" + "ef" * 32, "released_amount": "1.0"}


class _ChainRPC:
    """ChainEscrowClient stand-in, extended from the #5103 harness with a
    programmable refund answer — the failing send is the audit's trigger."""

    def __init__(self):
        self.release_calls: list[dict] = []
        self.refund_calls: list[dict] = []
        self.release_answer: str = "inflight"  # inflight | success | error
        self.refund_answer: str = "success"  # success | error
        self.record: dict | None = None
        self.record_probe_fails = False

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        if self.release_answer == "inflight":
            return dict(INFLIGHT_PAYLOAD)
        if self.release_answer == "success":
            return dict(SUCCESS_PAYLOAD)
        raise RuntimeError("node unreachable")

    def refund(self, job_id, *, reason="timeout"):
        self.refund_calls.append({"job_id": job_id, "reason": reason})
        if self.refund_answer == "error":
            raise RuntimeError("node unreachable mid-refund")
        return "0x" + "99" * 32

    def get_escrow_record(self, job_id):
        if self.record_probe_fails:
            from agent_app.services.chain_escrow import EscrowRPCError

            raise EscrowRPCError("probe unreachable")
        return self.record

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        return []

    def transaction_probe(self, tx_hash, chain_id=None):
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        return None


class _DictStore:
    """The durability boundary, honestly minimal: whatever the manager writes
    through persists; in-memory-only mutations die with the instance. Shared
    across two manager constructions, it is exactly a service restart."""

    def __init__(self):
        self.rows: dict[str, object] = {}

    def save(self, entry) -> None:
        import copy

        self.rows[entry.escrow_id] = copy.deepcopy(entry)

    def load_all(self):
        import copy

        return [copy.deepcopy(e) for e in self.rows.values()]


def _make_env(monkeypatch, store):
    """Route+sweep harness over ONE store: real PaymentEscrow write-through,
    on-chain rows, fake node. Returns (client, escrow, rpc)."""
    escrow = PaymentEscrow(store=store)
    rpc = _ChainRPC()
    fake_state = MagicMock()
    fake_state.task_distributor = MagicMock()
    fake_state.task_distributor.submit_task = AsyncMock(return_value=True)
    fake_state.payment_escrow = escrow
    fake_state.escrow_rpc = rpc
    fake_state.load_balancer = None
    app = FastAPI()
    app.include_router(tasks_router.router, prefix="/v1")
    monkeypatch.setattr(tasks_router, "state", fake_state)
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
    monkeypatch.setattr(settings, "task_payment_escrow_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    return TestClient(app), escrow, rpc


@pytest.fixture
def env(monkeypatch):
    store = _DictStore()
    client, escrow, rpc = _make_env(monkeypatch, store)
    return client, escrow, rpc, store


def _restart(monkeypatch, store):
    """A service restart, honestly: a NEW PaymentEscrow over the SAME store —
    only what reached the durable write-through survives."""
    return _make_env(monkeypatch, store)


def _locked_onchain(escrow: PaymentEscrow, task_id: str, *, expired: bool = False, amount: int = 100):
    entry = escrow.create_escrow(task_id=task_id, chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=amount)
    escrow.lock(entry.escrow_id, submitter=lambda *_a: LOCK_TX)
    entry.tx_hash_lock = LOCK_TX
    entry.expires_at = time.time() + (-60.0 if expired else 3600.0)
    return entry


def _matching_record(amount_units: int = 100, **over):
    from aitbc.utils.units import units_to_ait

    record = {
        "buyer": BUYER,
        "provider": PROVIDER,
        "amount": str(units_to_ait(amount_units)),
        "lock_tx_hash": LOCK_TX,
        "state": "locked",
    }
    record.update(over)
    return record


def _release_intent_then_failed_refund(client, escrow, rpc, task_id):
    """The audit's exact setup: a stored release intent, then an operator
    refund whose chain send fails — the service answers 502."""
    rpc.release_answer = "inflight"
    entry = _locked_onchain(escrow, task_id)
    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "first adjudication"})
    assert resp.status_code == 202, resp.text
    rpc.refund_answer = "error"
    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "operator rethought"})
    assert resp.status_code == 502, f"the failed send must surface as 502, got {resp.status_code}: {resp.text}"
    return entry


# ---------------------------------------------------------------- defect pins


class TestFailedRefundRestart:
    def test_p1_no_release_after_restart(self, env, monkeypatch):
        """P1 — the audit's repro verbatim: failed refund, restart, sweep —
        the provider must NOT be paid. Pre-fix the rehydrated stale release
        intent drives exactly that."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-p1")

        client2, escrow2, rpc2 = _restart(monkeypatch, store)
        rpc2.refund_calls.clear()
        rpc2.release_calls.clear()
        _escrow_sweep_once(escrow2)

        after = escrow2.get_escrow(entry.escrow_id)
        assert not rpc2.release_calls, (
            f"DOUBLE DECISION — the stale release intent paid the provider "
            f"against the operator's newest adjudication: {rpc2.release_calls}"
        )
        assert after.status != EscrowStatus.RELEASED, "the operator's refund adjudication was overruled by a ghost"

    def test_p2_refund_finished_after_restart(self, env, monkeypatch):
        """P2 — the done-when's second half: after the restart the sweep
        FINISHES the stored refund — the row converges terminal REFUNDED."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-p2")

        client2, escrow2, rpc2 = _restart(monkeypatch, store)
        rpc2.refund_answer = "success"
        rpc2.refund_calls.clear()
        _escrow_sweep_once(escrow2)

        after = escrow2.get_escrow(entry.escrow_id)
        assert rpc2.refund_calls, "the stored refund decision must re-drive after the restart"
        assert after.status == EscrowStatus.REFUNDED, f"the refund must finish, got {after.status}"
        assert not rpc2.release_calls

    def test_p3_decision_durable_in_store_despite_failed_send(self, env):
        """P3 — the durability core: even with the send failing, the store
        carries the refund decision AND the release clearing the moment the
        call returns. Pre-fix nothing of either reached the store."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-p3")

        stored = store.rows.get(entry.escrow_id)
        assert stored is not None
        assert stored.metadata.get("operator_refund_reason") == "operator rethought", (
            f"the refund decision never reached the store: {sorted(stored.metadata)}"
        )
        assert not stored.metadata.get("operator_release_reason"), (
            "the stale release intent survived in the store — the restart re-drives it"
        )

    def test_p5_chain_proven_refund_adopted_after_restart(self, env, monkeypatch):
        """P5 — the mirror of release adoption: the failed send actually
        landed and sealed while the service was down. The sweep must adopt
        the chain truth — terminal REFUNDED, no second send (which the chain
        would dedup, but the books must not depend on that)."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-p5")

        client2, escrow2, rpc2 = _restart(monkeypatch, store)
        rpc2.record = _matching_record(state="refunded", refunded_at=time.time(), refund_tx_hash="0x" + "99" * 32)
        rpc2.refund_calls.clear()
        _escrow_sweep_once(escrow2)

        after = escrow2.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.REFUNDED, f"chain-proven refund must adopt, got {after.status}"
        assert not rpc2.refund_calls, (
            "the chain already shows the refund sealed — a second send means the pass "
            "re-drives instead of adopting, and the books depend on chain dedup forever"
        )
        assert not rpc2.release_calls, "the stale release must never fire"


# ------------------------------------------------------------- write-durability


class TestWriteBeforeSend:
    def test_p4_persist_failure_stops_the_send(self, env, monkeypatch):
        """P4 — the #5103 durability argument mirrored: an adjudication that
        cannot be persisted must never go on-chain — that recreates the exact
        hole the write closes. The chain sees nothing."""
        client, escrow, rpc, store = env
        entry = _locked_onchain(escrow, "t-p4")

        def broken_save(e):
            raise RuntimeError("store write failed")

        store.save = broken_save
        refund_calls_before = len(rpc.refund_calls)
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "adjudicated"})
        assert resp.status_code in (500, 502, 409), f"unexpected answer {resp.status_code}"
        assert len(rpc.refund_calls) == refund_calls_before, (
            "the refund hit the chain although its decision never persisted — the hole verbatim"
        )

    def test_p6_newest_adjudication_wins_symmetric(self, env, monkeypatch):
        """P6 — symmetry: refund intent stored (send fails), then the operator
        RELEASES — the release is now the newest word and the refund intent
        must not drive the sweep either."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-p6")

        rpc.release_answer = "inflight"
        rpc.refund_answer = "success"
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "final word: release"})
        assert resp.status_code in (200, 202), resp.text

        stored = store.rows.get(entry.escrow_id)
        assert stored.metadata.get("operator_release_reason") == "final word: release"
        assert not stored.metadata.get("operator_refund_reason"), (
            "stale refund intent survived the newer release — both directions could fire"
        )


# ------------------------------------------------------------------- controls


class TestControls:
    def test_c1_probe_failure_defers_everything(self, env, monkeypatch):
        """C1 — after the restart, a chain probe that cannot answer defers
        the row: nothing sends in either direction this pass."""
        client, escrow, rpc, store = env
        entry = _release_intent_then_failed_refund(client, escrow, rpc, "t-c1")

        client2, escrow2, rpc2 = _restart(monkeypatch, store)
        rpc2.record_probe_fails = True
        rpc2.refund_calls.clear()
        rpc2.release_calls.clear()
        _escrow_sweep_once(escrow2)

        assert not rpc2.refund_calls, "an unprobed row must never be refunded blind"
        assert not rpc2.release_calls
        after = escrow2.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.LOCKED

    def test_c2_contradiction_row_sends_nothing(self, env, monkeypatch):
        """C2 — a corruption-shaped row carrying BOTH intents: neither
        direction may fire — a machine picking either side is picking the
        operator's pocket one way or the other."""
        client, escrow, rpc, store = env
        entry = _locked_onchain(escrow, "t-c2")
        entry.metadata["operator_release_reason"] = "corruption shape"
        entry.metadata["operator_release_at"] = time.time() - 100
        entry.metadata["operator_refund_reason"] = "corruption shape"
        entry.metadata["operator_refund_at"] = time.time()
        escrow.persist_entry(entry)

        rpc.refund_calls.clear()
        rpc.release_calls.clear()
        entry.expires_at = time.time() - 60.0
        escrow.persist_entry(entry)
        _escrow_sweep_once(escrow)

        assert not rpc.release_calls, "a contradictory row must never release"
        # the expiry refund path and the operator pass alike must hold off
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.LOCKED, f"a contradiction needs a human, got {after.status}"

    def test_c3_successful_refund_terminal_immediately(self, env):
        """C3 — control, both eras: the send succeeds — terminal REFUNDED at
        once, no pass involvement needed."""
        client, escrow, rpc, store = env
        entry = _locked_onchain(escrow, "t-c3")
        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "clean"})
        assert resp.status_code == 200, resp.text
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.REFUNDED

    def test_c4_plain_expired_row_still_refunds(self, env):
        """C4 — control, both eras: a row with no operator intent at all
        expires and refunds exactly as before the operator machinery."""
        client, escrow, rpc, store = env
        entry = _locked_onchain(escrow, "t-c4", expired=True)
        expired = _escrow_sweep_once(escrow)
        after = escrow.get_escrow(entry.escrow_id)
        assert after.status == EscrowStatus.REFUNDED
        assert any(e.escrow_id == entry.escrow_id for e in expired)
