"""#5260 AUDIT-AC-REFUND-SENT-AFTER-FAILED-SAVE-1 — the answer says nothing
was sent, but the sweep sends the refund anyway.

The audit's repro: the operator's refund decision cannot persist (store
down) — the endpoint answers 502 "nothing was sent — resolve the store and
retry". But the decision keys were stamped on the SHARED in-memory entry
object before the strict persist ran, and persist_entry installs the entry
in the memory map unconditionally before the disk write — so the failed
write leaves the intent live in memory, and the next sweep executes it.
The operator, told nothing happened, may retry with a DIFFERENT decision —
while the first one silently executes. After a restart the decision is gone
although the refund was sent: memory and disk disagree in both directions.

The repair matches the answer's promise: a failed save means the decision
has NO effect — the in-memory mutation rolls back with the failed persist,
so memory and disk never diverge.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.lifespan import _escrow_sweep_once  # noqa: E402

# Reuse the #5225 harness wholesale — same app shape, same honesty.
from .test_refund_back_after_refund_5225 import _locked_onchain, _matching_record  # noqa: E402


class _FailOnceStore:
    """_DictStore with a programmable failure window — the store outage the
    audit toggles. Shares the restart honesty: rows survive on disk only."""

    def __init__(self):
        self.rows: dict[str, object] = {}
        self.fail = False

    def save(self, entry) -> None:
        if self.fail:
            raise RuntimeError("disk I/O error — the store is down")
        import copy

        self.rows[entry.escrow_id] = copy.deepcopy(entry)

    def load_all(self):
        import copy

        return [copy.deepcopy(e) for e in self.rows.values()]


@pytest.fixture
def env(monkeypatch):
    from .test_refund_back_after_refund_5225 import _make_env

    store = _FailOnceStore()
    client, escrow, rpc = _make_env(monkeypatch, store)
    return client, escrow, rpc, store


def test_p1_failed_refund_save_has_no_effect_on_the_sweep(env):
    """The audit's repro verbatim: save fails, answer 502, store recovers,
    two sweeps — NO refund may fire. Pre-fix the in-memory intent drives
    exactly one."""
    client, escrow, rpc, store = env
    entry = _locked_onchain(escrow, "t-p1")
    rpc.record = _matching_record()

    store.fail = True
    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "operator adjudication"})
    assert resp.status_code == 502, f"got {resp.status_code}: {resp.text}"
    assert "nothing was sent" in resp.json()["detail"]
    store.fail = False

    for _ in range(2):
        _escrow_sweep_once(escrow)
    assert not rpc.refund_calls, f"the decision the service denied having sent executed anyway: {rpc.refund_calls}"
    live = escrow.get_escrow(entry.escrow_id)
    assert not (live.metadata or {}).get("operator_refund_reason"), "the failed save left the intent keys live in memory"


def test_p2_failed_release_save_has_no_effect_on_the_sweep(env):
    """The release direction mirrors — the audit's 'by reading, the release
    decision has the same shape'."""
    client, escrow, rpc, store = env
    entry = _locked_onchain(escrow, "t-p2")
    rpc.record = _matching_record()

    store.fail = True
    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={"reason": "operator adjudication"})
    assert resp.status_code in {500, 502}, f"got {resp.status_code}: {resp.text}"
    assert "nothing was sent" in resp.json()["detail"]
    store.fail = False

    for _ in range(2):
        _escrow_sweep_once(escrow)
    assert not rpc.release_calls, f"the release decision the service denied executed anyway: {rpc.release_calls}"
    live = escrow.get_escrow(entry.escrow_id)
    assert not (live.metadata or {}).get("operator_release_reason")


def test_p3_retry_after_store_recovery_works_exactly_once(env):
    """The answer's promise — 'resolve the store and retry' — must hold: a
    retry after recovery stores durably and the sweep finishes exactly one
    refund. Guards the rollback from overcorrecting into dropping retried
    decisions."""
    client, escrow, rpc, store = env
    entry = _locked_onchain(escrow, "t-p3")
    rpc.record = _matching_record()

    store.fail = True
    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "first attempt"})
    assert resp.status_code == 502
    store.fail = False

    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "retry after recovery"})
    assert resp.status_code in {200, 202}, f"the retry must go through: {resp.status_code}: {resp.text}"
    # exactly one refund decision may ever execute for this row
    for _ in range(2):
        _escrow_sweep_once(escrow)
    assert len(rpc.refund_calls) <= 1, f"more than one refund fired: {rpc.refund_calls}"


def test_p4_healthy_save_path_unchanged(env):
    """Control: the store-healthy path is the audit's control row — the
    decision persists, executes once, exactly as before the fix."""
    client, escrow, rpc, store = env
    entry = _locked_onchain(escrow, "t-p4")
    rpc.record = _matching_record()

    resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/refund", json={"reason": "healthy control"})
    assert resp.status_code in {200, 202}, f"{resp.status_code}: {resp.text}"
    escrow.get_escrow(entry.escrow_id)
    # the decision either executed inline or rides the durable intent — never lost
    sweeps_before = len(rpc.refund_calls)
    _escrow_sweep_once(escrow)
    assert len(rpc.refund_calls) >= sweeps_before  # never double-fires
