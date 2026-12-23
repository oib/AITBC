"""Pins for #3255: cross-chain governance routes relay client-signed txs.

``propagate`` and ``execute-cross-chain`` used to build tx_data with
``"signature": ""`` and no fee/nonce, then call ``submit_transaction`` — the
node's ``verify_transaction_signature`` rejects an empty signature, so every
target landed in ``failed[]`` and the routes could never succeed. Now each
target chain needs a per-chain client-signed tx in ``signed_txs``, verified
against the proposal's own payload fields before relay.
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
    """The suite shares one throwaway DB — rows this file's proposals leave
    (proposer profile, proposal rows) must not leak into count/pagination
    pins like test_list_offset."""
    yield
    conn = sqlite3.connect(test_database_path)
    try:
        conn.execute("DELETE FROM proposals WHERE proposer_id = ?", (ADDR,))
        conn.execute("DELETE FROM governance_profiles WHERE user_id = ?", (ADDR,))
        conn.commit()
    finally:
        conn.close()


def _create_proposal(client: TestClient) -> str:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "propagate me",
            "description": "cross-chain pin",
            "category": "general",
            # #5194: without an explicit type the record never canonicalizes
            # (resolve reads the input dict, not the model default) — the
            # payload stays empty and every execute path now refuses it as a
            # divergence. Real proposals carry the type that stamps the record.
            "proposal_type": "general",
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),  # 8d: inside merged #3246 bounds (min = 7200 blocks x 81s)
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 200, r.text
    return r.json()["proposal_id"]


def _propose_tx(proposal_id: str, chain_id: str, **payload_overrides) -> dict[str, Any]:
    payload = {
        "type": "GOVERNANCE_PROPOSE",
        "proposal_id": proposal_id,
        "proposer": ADDR,
        "title": "propagate me",
        "description": "cross-chain pin",
        "proposal_type": "general",
        "parameters": {},
        # #5119: the propagate route now binds execution_payload too — the
        # record is type general, so the resolved form is this stamp.
        "execution_payload": {"action": "general"},
        "chain_id": chain_id,
        # Fields the node's TransactionRequest.validate_payload injects.
        "to": ADDR,
        "amount": 0,
    }
    payload.update(payload_overrides)
    return {
        "from": ADDR,
        "to": ADDR,
        "amount": 0,
        "fee": 1,
        "nonce": 0,
        "type": "GOVERNANCE_PROPOSE",
        "chain_id": chain_id,
        "payload": payload,
        "signature": "0x" + "cd" * 65,
    }


def _patch_submit(monkeypatch, submitted: list[dict]):
    from governance_service.clients.blockchain import BlockchainClient

    async def _submit_signed(self, signed_tx):
        submitted.append(signed_tx)
        return {"tx_hash": f"0x{signed_tx['chain_id']}hash"}

    monkeypatch.setattr(BlockchainClient, "submit_signed_governance_tx", _submit_signed)


def test_propagate_relays_client_signed_txs(client: TestClient, monkeypatch) -> None:
    pid = _create_proposal(client)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    signed_txs = {c: _propose_tx(pid, c) for c in ("ait-side-1", "ait-side-2")}
    r = client.post(
        f"/v1/governance/proposals/{pid}/propagate",
        json=_signed({"target_chains": ["ait-side-1", "ait-side-2"], "signed_txs": signed_txs}),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body["propagated_to"]) == ["ait-side-1", "ait-side-2"]
    assert body["failed"] == []
    assert sorted(s["chain_id"] for s in submitted) == ["ait-side-1", "ait-side-2"]
    # The relayed tx is the client's own signed tx, verbatim.
    assert submitted[0]["signature"] == "0x" + "cd" * 65


def test_propagate_chain_without_signed_tx_fails_only_that_chain(client: TestClient, monkeypatch) -> None:
    pid = _create_proposal(client)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    r = client.post(
        f"/v1/governance/proposals/{pid}/propagate",
        json=_signed(
            {
                "target_chains": ["ait-side-1", "ait-side-2"],
                "signed_txs": {"ait-side-1": _propose_tx(pid, "ait-side-1")},
            }
        ),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["propagated_to"] == ["ait-side-1"]
    assert body["failed"] == ["ait-side-2"]
    assert [s["chain_id"] for s in submitted] == ["ait-side-1"]


def test_propagate_rejects_payload_that_is_not_the_proposal(client: TestClient, monkeypatch) -> None:
    """A valid signature over altered proposal fields must not propagate."""
    pid = _create_proposal(client)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    forged = _propose_tx(pid, "ait-side-1", title="a different proposal")
    r = client.post(
        f"/v1/governance/proposals/{pid}/propagate",
        json=_signed({"target_chains": ["ait-side-1"], "signed_txs": {"ait-side-1": forged}}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["propagated_to"] == []
    assert r.json()["failed"] == ["ait-side-1"]
    assert submitted == []


def test_propagate_rejects_wrong_chain_binding(client: TestClient, monkeypatch) -> None:
    pid = _create_proposal(client)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    # Signed for ait-side-2 but submitted under the ait-side-1 key.
    r = client.post(
        f"/v1/governance/proposals/{pid}/propagate",
        json=_signed({"target_chains": ["ait-side-1"], "signed_txs": {"ait-side-1": _propose_tx(pid, "ait-side-2")}}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["failed"] == ["ait-side-1"]
    assert submitted == []


# #5122: voting must be over for execution — a fixed past timestamp is enough
# (these tests never read it beyond the end-of-voting comparison).
_PAST_VOTING_END = "2020-01-01T00:00:00+00:00"


def _set_proposal_succeeded(test_database_path, pid: str, target_chains: list[str]) -> None:
    conn = sqlite3.connect(test_database_path)
    try:
        # #5122: the timelock anchor is the recorded real voting-end height, and
        # voting itself must be over — pre-fix these rows executed with voting_ends
        # still in the future, which is exactly the defect the anchor closes.
        conn.execute(
            "UPDATE proposals SET status=?, block_height=?, voting_ends_block=?, voting_ended_height=?, voting_ends=?, proposal_value=? WHERE proposal_id=?",
            (
                "succeeded",
                100,
                100,
                100,
                _PAST_VOTING_END,
                json.dumps({"target_chains": target_chains}),
                pid,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _exec_tx(proposal_id: str, chain_id: str, execution_payload: dict) -> dict[str, Any]:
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
            "execution_payload": execution_payload,
        },
        "signature": "0x" + "ef" * 65,
    }


def test_execute_cross_chain_requires_sealed_payload(client: TestClient, test_database_path, monkeypatch) -> None:
    """No sealed execution_payload on the target chain → fail locally, no relay."""
    from governance_service.clients.blockchain import BlockchainClient

    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"])
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    async def _head(self, chain_id=None):
        return 10**9

    async def _no_sealed(self, proposal_id, chain_id=None):
        return None

    monkeypatch.setattr(BlockchainClient, "get_block_height", _head)
    monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _no_sealed)

    r = client.post(
        f"/v1/governance/proposals/{pid}/execute-cross-chain",
        json=_signed({"signed_txs": {"ait-side-1": _exec_tx(pid, "ait-side-1", {"k": "v"})}}),
    )
    assert r.status_code == 200, r.text
    assert r.json()["executed_on"] == []
    assert r.json()["failed"] == ["ait-side-1"]
    assert submitted == []


def test_execute_cross_chain_relays_signed_executes(client: TestClient, test_database_path, monkeypatch) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"])
    # #5194: the sealed payload must equal the record — a general-type
    # proposal canonicalizes to this stamp — or the route refuses as a
    # divergence. (Pre-#5194 this test sealed {"sealed": True}, which only
    # passed because the route compared nothing with the record.)
    sealed_payload = {"action": "general"}
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)

    async def _head(self, chain_id=None):
        return 10**9

    async def _sealed(self, proposal_id, chain_id=None):
        return {"execution_payload": sealed_payload}

    monkeypatch.setattr(BlockchainClient, "get_block_height", _head)
    monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)

    r = client.post(
        f"/v1/governance/proposals/{pid}/execute-cross-chain",
        json=_signed({"signed_txs": {"ait-side-1": _exec_tx(pid, "ait-side-1", sealed_payload)}}),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed_on"] == ["ait-side-1"]
    assert body["failed"] == []
    assert len(submitted) == 1
    assert submitted[0]["type"] == "GOVERNANCE_EXECUTE"
