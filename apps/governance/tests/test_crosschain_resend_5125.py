"""AUDIT-GOV-CROSSCHAIN-ADMISSION-IS-DONE-1 (#5125): dropped cross-chain EXECUTEs must be resendable.

``execute-cross-chain`` records a chain as executed the moment the pool
accepts the tx; a dropped or rejected EXECUTE is never sent again because
the record says done. The stored hash is always empty — the route reads
``tx_hash`` but the node answers ``transaction_hash``. Done-when: a dropped
cross-chain EXECUTE can be sent again through the route, and the stored
hash is the one on chain.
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
            "title": "cross-chain resend",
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


class _ChainProbe:
    """What the target chain would answer. ``sealed`` is the sealed-proposal
    view (always carrying the PROPOSE's execution_payload, executed or not);
    ``tx`` is the hash lookup — None means nowhere, neither table nor mempool."""

    def __init__(self, *, executed: bool = False, tx: dict | None = None):
        self.executed = executed
        self.tx = tx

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
            return probe.tx

        async def _head(client, chain_id=None):
            return 10**9

        monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)
        monkeypatch.setattr(BlockchainClient, "get_transaction", _tx)
        monkeypatch.setattr(BlockchainClient, "get_block_height", _head)


def _patch_submit(monkeypatch, submitted: list[dict], *, accept: bool = True) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    async def _submit_signed(self, signed_tx):
        if not accept:
            raise ConnectionError("node refused")
        submitted.append(signed_tx)
        # The REAL node answer shape — transaction_hash, not tx_hash.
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


# --- the audit's matrix ---


def test_node_refuse_is_retried_control(client, monkeypatch, test_database_path):
    """Control: a refused submit already retries — failed never records."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted, accept=False)
    _ChainProbe().install(monkeypatch)
    first = _call(client, pid)
    assert first["failed"] == [CHAIN]
    second = _call(client, pid)
    assert second["failed"] == [CHAIN]
    # Refused sends never reach the submit call's success path — the record
    # stays empty, so retry is the pre-existing correct shape.


def test_dropped_execute_is_sent_again(client, monkeypatch, test_database_path):
    """The done-when: accepted, then the tx vanishes — neither sealed nor
    pooled. The next call must send it again."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx=None).install(monkeypatch)
    _call(client, pid)
    assert len(submitted) == 1
    second = _call(client, pid)
    assert len(submitted) == 2, f"a dropped EXECUTE must be sent again — sent {len(submitted)}"
    assert CHAIN not in second["skipped_already_executed"], second


def test_stored_hash_is_the_one_on_chain(client, monkeypatch, test_database_path):
    """The node answers transaction_hash — the record must carry it."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"state": "pending"}).install(monkeypatch)
    _call(client, pid)
    rec = _record(test_database_path, pid)
    assert rec.get("tx_hash") == HASH, rec


def test_pending_execute_is_not_resent(client, monkeypatch, test_database_path):
    """A live pooled EXECUTE must not be double-sent — the chain refuses
    dupes and a second spend is pure waste."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"state": "pending"}).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"a still-pending EXECUTE must not be resent — sent {len(submitted)}"


def test_sealed_execution_marks_the_record_executed(client, monkeypatch, test_database_path):
    """'Executed' is the chain's word, not the pool's: once the sealed view
    says executed, the record flips and later calls skip."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    probe = _ChainProbe(executed=False, tx={"state": "pending"})
    probe.install(monkeypatch)
    _call(client, pid)
    rec = _record(test_database_path, pid)
    assert rec.get("status") != "executed", f"submitted must not be recorded as executed: {rec}"
    probe.executed = True
    second = _call(client, pid)
    assert len(submitted) == 1
    rec = _record(test_database_path, pid)
    assert rec.get("status") == "executed", rec
    assert CHAIN in second["skipped_already_executed"], second


def test_submitted_record_is_not_the_executed_lie(client, monkeypatch, test_database_path):
    """Acceptance by the pool is submission, not execution — the record must
    say so from the first write."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"state": "pending"}).install(monkeypatch)
    _call(client, pid)
    rec = _record(test_database_path, pid)
    assert rec.get("status") == "submitted", rec
