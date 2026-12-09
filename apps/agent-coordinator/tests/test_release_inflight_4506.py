"""#4506 pins — chain_escrow.release must not treat 202 inflight as terminal.

Before the fix, ``make_release_submitter`` read ``tx_hash`` out of ANY non-4xx
response — and the chain's 202 inflight payload carries the in-flight hash in
exactly that field (#4491). The payment-escrow row went terminally RELEASED
during the pre-seal window: the terminality lie these tests pin against.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.routers.tasks_escrow import _stamp_inflight_release  # noqa: E402
from agent_app.services.chain_escrow import (  # noqa: E402
    EscrowReleaseInflight,
    EscrowRPCError,
    make_release_submitter,
)

INFLIGHT_PAYLOAD = {
    "success": False,
    "inflight": True,
    "tx_hash": "0xinflight123",
    "settlement_status": "inflight",
    "released_amount": "0",
}

SUCCESS_PAYLOAD = {
    "success": True,
    "tx_hash": "0xsealed456",
    "released_amount": "100",
}


class _FakeClient:
    def __init__(self, payload):
        self._payload = payload

    def release(self, *a, **k):
        return dict(self._payload)


def test_inflight_payload_raises_not_returns():
    submitter = make_release_submitter(_FakeClient(INFLIGHT_PAYLOAD), "job1")
    with pytest.raises(EscrowReleaseInflight) as exc_info:
        submitter("chain", "frm", "to", 100)
    assert exc_info.value.tx_hash == "0xinflight123"


def test_success_payload_returns_hash_unchanged():
    submitter = make_release_submitter(_FakeClient(SUCCESS_PAYLOAD), "job1")
    assert submitter("chain", "frm", "to", 100) == "0xsealed456"


def test_success_false_without_inflight_or_hash_raises_plain_rpc_error():
    submitter = make_release_submitter(_FakeClient({"success": False}), "job1")
    with pytest.raises(EscrowRPCError) as exc_info:
        submitter("chain", "frm", "to", 100)
    assert not isinstance(exc_info.value, EscrowReleaseInflight)


def test_manager_release_stays_locked_on_inflight(tmp_path, monkeypatch):
    """The terminality contract: an inflight raise must leave the payment
    row LOCKED with no release hash — the pre-fix behavior marked it
    RELEASED (terminal) with the unsealed in-flight hash."""
    import os

    os.environ.setdefault("SECRET_KEY", "test-secret-key")
    from aitbc.crypto import EscrowStatus, PaymentEscrow

    monkeypatch.setenv("PAYMENT_ESCROW_DB", str(tmp_path / "escrows.db"))
    mgr = PaymentEscrow()
    entry = mgr.create_escrow(task_id="job1", chain_id="testchain", requester="req", agent="agent", amount=100)
    mgr.lock(entry.escrow_id, submitter=lambda *a: "0xlock")

    submitter = make_release_submitter(_FakeClient(INFLIGHT_PAYLOAD), "job1")
    with pytest.raises(EscrowReleaseInflight):
        mgr.release(entry.escrow_id, submitter=submitter)

    after = mgr.get_escrow(entry.escrow_id)
    assert after.status == EscrowStatus.LOCKED
    assert not after.tx_hash_release


def test_manager_release_commits_on_success(tmp_path, monkeypatch):
    """Regression guard: a true success still settles the row."""
    import os

    os.environ.setdefault("SECRET_KEY", "test-secret-key")
    from aitbc.crypto import EscrowStatus, PaymentEscrow

    monkeypatch.setenv("PAYMENT_ESCROW_DB", str(tmp_path / "escrows2.db"))
    mgr = PaymentEscrow()
    entry = mgr.create_escrow(task_id="job1", chain_id="testchain", requester="req", agent="agent", amount=100)
    mgr.lock(entry.escrow_id, submitter=lambda *a: "0xlock")

    submitter = make_release_submitter(_FakeClient(SUCCESS_PAYLOAD), "job1")
    released = mgr.release(entry.escrow_id, submitter=submitter)
    assert released.status == EscrowStatus.RELEASED
    assert released.tx_hash_release == "0xsealed456"


class _RecordingMgr:
    def __init__(self):
        self.persisted = 0

    def persist_entry(self, entry):
        self.persisted += 1


class _Entry:
    def __init__(self):
        self.metadata = {}
        self.escrow_id = "esc1"


def test_stamp_inflight_release_records_hash_and_persists():
    entry = _Entry()
    mgr = _RecordingMgr()
    exc = EscrowReleaseInflight("inflight", tx_hash="0xinflight123")
    _stamp_inflight_release(mgr, entry, exc)
    assert entry.metadata["release_inflight_tx_hash"] == "0xinflight123"
    assert mgr.persisted == 1


def test_stamp_inflight_release_no_hash_is_noop():
    entry = _Entry()
    mgr = _RecordingMgr()
    exc = EscrowReleaseInflight("inflight", tx_hash=None)
    _stamp_inflight_release(mgr, entry, exc)
    assert "release_inflight_tx_hash" not in entry.metadata
    assert mgr.persisted == 0
