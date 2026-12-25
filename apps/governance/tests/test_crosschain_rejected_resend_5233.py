"""AUDIT-GOV-REJECTED-EXECUTE-NOT-RESENT-1 (#5233): a cross-chain EXECUTE
rejected by the target chain is never sent again.

#5125 fixed the dropped shape (the hash is nowhere) but not the rejected
one: the node keeps rejected transactions and answers them with
``status: rejected``, and the reconcile keeps the record as soon as the
node returns anything (``if tx_now is not None: continue``) — although the
comment above it says rejected ones are dropped and sent again. Every
further call reports the chain under ``skipped_already_executed`` while
nothing was ever executed there.

Done when: a test with a rejected transaction sends it again, and the
chain is not reported as executed.

The safety argument (the auditor's): resending cannot execute twice — the
chain refuses a duplicate EXECUTE of the same proposal, and #2745 makes a
live resubmission read as pending rather than rejected, so a rejected
answer means nothing is in flight right now.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi.testclient import TestClient

from governance_service.main import app

PRIVKEY = "0x" + "22" * 32
ADDR = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x"))).public_key.to_checksum_address()
CHAIN = "ait-side-1"
HASH = "0x" + "ab" * 32


def _sign_body(private_key: str, payload: dict[str, Any]) -> str:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _signed(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    out["caller_address"] = ADDR
    out["timestamp"] = time.time()
    out["signature"] = _sign_body(PRIVKEY, {k: v for k, v in out.items() if k != "signature"})
    return out


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _cleanup_own_rows(test_database_path):
    yield
    conn = sqlite3.connect(test_database_path)
    try:
        conn.execute("DELETE FROM proposals WHERE proposer_id = ?", (ADDR,))
        conn.execute("DELETE FROM governance_profiles WHERE user_id = ?", (ADDR,))
        conn.commit()
    finally:
        conn.close()


_PAST_VOTING_END = "2020-01-01T00:00:00+00:00"


def _create_succeeded(client: TestClient, test_database_path) -> str:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "cross-chain rejected resend",
            "description": "pin",
            "category": "general",
            "proposal_type": "general",
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 200, r.text
    pid = r.json()["proposal_id"]
    conn = sqlite3.connect(test_database_path)
    try:
        conn.execute(
            "UPDATE proposals SET status=?, block_height=?, voting_ends_block=?, voting_ended_height=?, voting_ends=?, proposal_value=? WHERE proposal_id=?",
            ("succeeded", 100, 100, 100, _PAST_VOTING_END, json.dumps({"target_chains": [CHAIN]}), pid),
        )
        conn.commit()
    finally:
        conn.close()
    return pid


def _exec_tx(proposal_id: str, chain_id: str) -> dict[str, Any]:
    return {
        "from": ADDR,
        "to": ADDR,
        "amount": 0,
        "fee": 1,
        "nonce": 0,
        "type": "GOVERNANCE_EXECUTE",
        "chain_id": chain_id,
        "payload": {
            "proposal_id": proposal_id,
            "executor": ADDR,
            "chain_id": chain_id,
            "execution_payload": {"action": "general"},
        },
        "signature": "0x" + "ef" * 65,
    }


# The realistic rejected-row answer shape the node returns (#669 metadata):
REJECTED_TX = {
    "tx_hash": HASH,
    "status": "rejected",
    "rejected_reason": "payload mismatch",
    "rejected_at_height": 104,
}


class _ChainProbe:
    """Same shape as the #5125 probe: ``sealed`` is the sealed-proposal view,
    ``tx`` the hash lookup. ``tx_error`` makes the probe raise — the node's
    answer unreadable."""

    def __init__(self, *, executed: bool = False, tx: dict | None = None, tx_error: bool = False):
        self.executed = executed
        self.tx = tx
        self.tx_error = tx_error

    def install(self, monkeypatch) -> None:
        from governance_service.clients.blockchain import BlockchainClient

        probe = self

        async def _sealed(client, proposal_id, chain_id=None):
            return {
                "executed": probe.executed,
                "execution_payload": {"action": "general"},
                "execute_tx_hash": HASH if probe.executed else None,
                "execute_block_height": 100 if probe.executed else None,
            }

        async def _tx(client, tx_hash, chain_id=None):
            if probe.tx_error:
                raise ConnectionError("node unreachable")
            return probe.tx

        async def _head(client, chain_id=None):
            return 10**9

        monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)
        monkeypatch.setattr(BlockchainClient, "get_transaction", _tx)
        monkeypatch.setattr(BlockchainClient, "get_block_height", _head)


def _patch_submit(monkeypatch, submitted: list[dict]) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    async def _submit_signed(self, signed_tx):
        submitted.append(signed_tx)
        return {"transaction_hash": HASH}

    monkeypatch.setattr(BlockchainClient, "submit_signed_governance_tx", _submit_signed)


def _call(client: TestClient, pid: str) -> dict:
    r = client.post(
        f"/v1/governance/proposals/{pid}/execute-cross-chain",
        json=_signed({"signed_txs": {CHAIN: _exec_tx(pid, CHAIN)}}),
    )
    assert r.status_code == 200, r.text
    return r.json()


def _record(test_database_path, pid: str) -> dict:
    conn = sqlite3.connect(test_database_path)
    try:
        row = conn.execute("SELECT proposal_metadata FROM proposals WHERE proposal_id=?", (pid,)).fetchone()
        meta = json.loads(row[0] or "{}")
        return (meta.get("cross_chain_executions") or {}).get(CHAIN) or {}
    finally:
        conn.close()


def test_p1_rejected_execute_is_sent_again(client, monkeypatch, test_database_path):
    """The done-when verbatim: the chain rejected the EXECUTE — the next
    call sends it again, and the chain is not reported as executed."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx=REJECTED_TX).install(monkeypatch)
    first = _call(client, pid)
    assert len(submitted) == 1
    assert first["executed_on"] == [CHAIN]
    second = _call(client, pid)
    assert len(submitted) == 2, f"a rejected EXECUTE must be sent again — sent {len(submitted)} total"
    assert CHAIN not in second["skipped_already_executed"], f"nothing was executed on {CHAIN}: {second}"


def test_p2_rejected_resend_converges_when_pooled(client, monkeypatch, test_database_path):
    """The realistic sequence: rejected → resend → the resubmission pools
    (#2745 reads it as pending) → no further resend. Recovery terminates."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    probe = _ChainProbe(executed=False, tx=REJECTED_TX)
    probe.install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 2
    probe.tx = {"state": "pending", "previously_rejected": True}
    third = _call(client, pid)
    assert len(submitted) == 2, f"a pooled resubmission must not be double-sent — sent {len(submitted)}"
    assert CHAIN in third["skipped_already_executed"], third


def test_p3_rejected_resubmission_pending_view_is_not_resent(client, monkeypatch, test_database_path):
    """The #2745 composition: a rejected row whose resubmission is pooled
    reads as pending-with-previously_rejected — a live EXECUTE, never
    double-sent even though the durable row underneath says rejected."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"state": "pending", "previously_rejected": True}).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"a live resubmission must not be double-sent — sent {len(submitted)}"


def test_p4_confirmed_but_declined_at_apply_is_sent_again(client, monkeypatch, test_database_path):
    """Repinned by #5252. The original control — "a confirmed EXECUTE keeps
    the record; anything but the exact rejected verdict is live" — scripted
    ``executed=False`` beside a confirmed seal, a pair the pre-#5252 chain
    could never produce: the sealed view's executed flag read bare
    transaction existence, so a confirmed EXECUTE always answered
    executed=true. Post-#5252 the flag is apply-truth, the pair is real,
    and it means exactly one thing: the chain sealed the tx but declined
    the execution at apply. That is a terminal death verdict like
    rejected — the chain never unseals and nothing ran — so the EXECUTE
    is sent again (safe: chain-side v48 counts only *applied* executions
    as duplicates). The live-shape controls this file's rejected logic
    must not over-fire on are now carried by p3 (pooled) and p6
    (statusless); #5252's own file carries the full matrix."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"tx_hash": HASH, "status": "confirmed", "block_height": 104}).install(monkeypatch)
    _call(client, pid)
    assert len(submitted) == 1
    second = _call(client, pid)
    assert len(submitted) == 2, (
        f"a sealed-but-declined EXECUTE must be sent again — sent {len(submitted)} total; "
        "the confirmed seal is terminal and the apply-truth probe says nothing executed"
    )
    assert CHAIN not in second["skipped_already_executed"], second


def test_p5_unreadable_probe_never_resends(client, monkeypatch, test_database_path):
    """Fail-closed: the hash probe raising keeps the record — unknown is not
    dead, and a double-send is worse than a delayed recovery."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx_error=True).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"an unreadable probe must never resend — sent {len(submitted)}"


def test_p6_statusless_answer_is_not_resent(client, monkeypatch, test_database_path):
    """Fail-direction: an answer carrying neither a rejected status nor a
    pending state is not evidence of death — only the exact verdict is."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"tx_hash": HASH}).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"a statusless answer must not resend — sent {len(submitted)}"


def test_p7_sealed_execution_wins_over_rejected_hash(client, monkeypatch, test_database_path):
    """Composition: the sealed view is consulted first — a proposal executed
    on the chain flips the record to executed even when the recorded hash
    reads rejected (the recorded hash is then simply wrong history)."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    probe = _ChainProbe(executed=False, tx=REJECTED_TX)
    probe.install(monkeypatch)
    _call(client, pid)
    probe.executed = True
    second = _call(client, pid)
    assert len(submitted) == 1, f"an executed proposal must not resend — sent {len(submitted)}"
    rec = _record(test_database_path, pid)
    assert rec.get("status") == "executed", rec
    assert CHAIN in second["skipped_already_executed"], second


def test_p8_resent_record_says_submitted_not_executed(client, monkeypatch, test_database_path):
    """The resend writes the honest record shape: submitted, never executed —
    the pool's acceptance is not the chain's word."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx=REJECTED_TX).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    rec = _record(test_database_path, pid)
    assert rec.get("status") == "submitted", rec
    assert rec.get("tx_hash") == HASH, rec
