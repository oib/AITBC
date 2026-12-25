"""#5240 pins: the #5194 x #5125 composition — resend only what the original
seal proves, refuse everything else.

MAIN-RED incident: #5194's fail-closed refusal compares the sealed payload
against the RAW record, but the chain seals the RESOLVED shape
(#5120/#5119) — so every legitimate cross-chain EXECUTE of a record that
resolution transforms (a general-type row with an empty or raw record, any
default-shaped parameter_change) is refused by construction and #5125's
recovery is inert in production. #5158 already settled the composed
semantics one door down: both the raw record shape AND its resolution
derive strictly from the record's own fields — either match binds, a
stranger's content matches neither.

Done-when pins live in the sibling files (test_crosschain_resend_5125 green
composed with the 5194 pins); this file pins the carve row directly:

- stranded-with-original-seal (sealed matches the record's resolution)
  resends — the recovery stays alive;
- stranded-without (sealed carries a stranger's payload) refuses even on
  the resend path — #5194's protection is not weakened.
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
STRANGER_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}
RESOLVED_GENERAL = {"action": "general"}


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
    """The production shape the incident lives on: created without an
    explicit proposal_type or execution_payload — the record carries the
    raw empty shape because #5120's canonicalization keys on the caller-
    supplied type, while resolution at PROPOSE time stamps the effective
    (default ``general``) type's action."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "carve pin",
            "description": "5240",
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
            "execution_payload": RESOLVED_GENERAL,
        },
        "signature": "0x" + "ef" * 65,
    }


def _install_chain(monkeypatch, sealed_payload: dict) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    async def _sealed(client, proposal_id, chain_id=None):
        return {
            "executed": False,
            "execution_payload": sealed_payload,
            "execute_tx_hash": None,
            "execute_block_height": None,
        }

    async def _tx(client, tx_hash, chain_id=None):
        return None  # the stranded shape — nothing anywhere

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


def test_p1_stranded_with_original_seal_resends(client, monkeypatch, test_database_path):
    """The carve's resend half: the stranded row whose sealed payload is
    exactly what the record's own resolution produces (the production
    general-row shape) — the refusal must NOT fire; the EXECUTE relays."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _install_chain(monkeypatch, RESOLVED_GENERAL)
    first = _call(client, pid)
    assert len(submitted) == 1, f"stranded-with-original-seal must resend — got failed={first['failed']}"
    assert CHAIN not in first["failed"], first


def test_p2_stranded_with_stranger_seal_refuses(client, monkeypatch, test_database_path):
    """The carve's refuse half: the stranded row whose sealed payload is a
    stranger's — #5194's protection must survive the composition. Both the
    first attempt and the resend-shaped retry refuse."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _install_chain(monkeypatch, STRANGER_PAYLOAD)
    first = _call(client, pid)
    assert len(submitted) == 0, "a stranger-sealed chain must never receive the honest proposer's relay"
    assert CHAIN in first["failed"], first
    second = _call(client, pid)
    assert len(submitted) == 0
    assert CHAIN in second["failed"], second


def test_p3_control_sealed_matching_raw_record_relays(client, monkeypatch, test_database_path):
    """Control: a chain whose sealed payload matches the record's raw shape
    (the pre-#5120 legacy-seal shape — empty + empty) still relays — the
    either-match is symmetric, exactly as #5158 specified one door down."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    # #5251: creation is typed now, so the record canonicalizes — the legacy
    # pre-#5120 empty-record shape this test pins must be constructed
    # deliberately, exactly as such rows exist in old databases.
    import sqlite3 as _sqlite3

    _conn = _sqlite3.connect(test_database_path)
    try:
        _conn.execute("UPDATE proposals SET execution_payload=NULL WHERE proposal_id=?", (pid,))
        _conn.commit()
    finally:
        _conn.close()

    # empty sealed — but the signed tx must then also carry the empty shape
    from governance_service.clients.blockchain import BlockchainClient

    async def _sealed(client, proposal_id, chain_id=None):
        return {"executed": False, "execution_payload": {}, "execute_tx_hash": None, "execute_block_height": None}

    async def _tx(client, tx_hash, chain_id=None):
        return None

    async def _head(client, chain_id=None):
        return 10**9

    monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)
    monkeypatch.setattr(BlockchainClient, "get_transaction", _tx)
    monkeypatch.setattr(BlockchainClient, "get_block_height", _head)

    def _empty_exec_tx(proposal_id: str, chain_id: str) -> dict[str, Any]:
        tx = _exec_tx(proposal_id, chain_id)
        tx["payload"]["execution_payload"] = {}
        return tx

    r = client.post(
        f"/v1/governance/proposals/{pid}/execute-cross-chain",
        json=_signed({"signed_txs": {CHAIN: _empty_exec_tx(pid, CHAIN)}}),
    )
    assert r.status_code == 200, r.text
    assert len(submitted) == 1, f"the legacy empty+empty shape must still relay — got {r.json()}"
