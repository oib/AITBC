"""#5194 pins (service): execute-cross-chain must not relay a payload nobody
voted on, an empty record is not a match, and a valueless parameter_change
is refused at creation (AUDIT-GOV-CROSSCHAIN-UNVOTED-PAYLOAD-1).

The audit's way 1: the cross-chain command and route compare nothing with
the record — the route checks the signed payload only against the same
sealed one it read from the chain, so when only a stranger's PROPOSE is
sealed the honest proposer's relay carries the stranger's payload. Way 2:
every consistency check keys on ``if record_payload`` — a proposal whose
record is empty (a valueless parameter_change canonicalizes to ``{}``)
skips the comparison on every path, so empty-record + stranger-sealed
signs and relays freely.

Controls: an unchanged proposal (record == sealed) still executes on every
path, and empty-record + empty-sealed is a match — the audit refuses only
the asymmetric case.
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

# The canonical record shape a general-type proposal carries post-#5120.
GENERAL_RECORD_PAYLOAD = {"action": "general"}
STRANGER_PAYLOAD = {"action": "parameter_change", "parameter": "governance_executors", "value": "0xstranger"}

_PAST_VOTING_END = "2020-01-01T00:00:00+00:00"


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


def _create_proposal(client: TestClient, **overrides) -> str:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = {
        "proposer_address": ADDR,
        "title": "cross-chain pin",
        "description": "5194",
        "category": "general",
        "proposal_type": "general",
        "voting_starts": now.isoformat(),
        "voting_ends": (now + timedelta(days=8)).isoformat(),
    }
    body.update(overrides)
    r = client.post("/v1/governance/proposals", json=_signed(body))
    assert r.status_code == 200, r.text
    return r.json()["proposal_id"]


def _set_proposal_succeeded(
    test_database_path, pid: str, target_chains: list[str], execution_payload: dict | None = None
) -> None:
    conn = sqlite3.connect(test_database_path)
    try:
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
        if execution_payload is not None:
            conn.execute(
                "UPDATE proposals SET execution_payload=? WHERE proposal_id=?",
                (json.dumps(execution_payload), pid),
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


def _patch_chain(monkeypatch, submitted: list[dict], sealed_payload: dict | None) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    async def _submit_signed(self, signed_tx):
        submitted.append(signed_tx)
        return {"tx_hash": f"0x{signed_tx['chain_id']}hash"}

    async def _head(self, chain_id=None):
        return 10**9

    async def _sealed(self, proposal_id, chain_id=None):
        if sealed_payload is None:
            return {}
        return {"execution_payload": sealed_payload}

    monkeypatch.setattr(BlockchainClient, "submit_signed_governance_tx", _submit_signed)
    monkeypatch.setattr(BlockchainClient, "get_block_height", _head)
    monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)


def _drive_cross_chain(client: TestClient, pid: str, chain: str, payload: dict) -> tuple[Any, list[dict]]:
    return (
        client.post(
            f"/v1/governance/proposals/{pid}/execute-cross-chain",
            json=_signed({"signed_txs": {chain: _exec_tx(pid, chain, payload)}}),
        ),
        payload,
    )


# ------------------------------------------------------- defect 1: the route
# compares the sealed payload with the record before relaying


def test_route_refuses_stranger_sealed_payload(client: TestClient, test_database_path, monkeypatch) -> None:
    """Audit way 1 row 2: only a stranger's PROPOSE sealed on the target
    chain. The signed tx faithfully echoes that sealed payload — and the
    route must still refuse, because it diverges from what voters approved."""
    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"])
    submitted: list[dict] = []
    _patch_chain(monkeypatch, submitted, STRANGER_PAYLOAD)

    r, _ = _drive_cross_chain(client, pid, "ait-side-1", STRANGER_PAYLOAD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed_on"] == [], f"stranger payload relayed: {body}"
    assert body["failed"] == ["ait-side-1"]
    assert submitted == []


def test_route_relays_when_sealed_matches_record(client: TestClient, test_database_path, monkeypatch) -> None:
    """Control: the unchanged proposal — sealed == the voted record — still
    executes on the cross-chain path."""
    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"])
    submitted: list[dict] = []
    _patch_chain(monkeypatch, submitted, GENERAL_RECORD_PAYLOAD)

    r, _ = _drive_cross_chain(client, pid, "ait-side-1", GENERAL_RECORD_PAYLOAD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed_on"] == ["ait-side-1"], body
    assert body["failed"] == []
    assert len(submitted) == 1


# ------------------------------------------------------- defect 2: empty record
# is not a match (route path)


def test_route_refuses_empty_record_with_nonempty_sealed(client: TestClient, test_database_path, monkeypatch) -> None:
    """Audit way 2: the record is empty (legacy valueless parameter_change
    shape) and the chain carries a stranger's non-empty payload. Empty is
    not a match — the route must refuse."""
    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"], execution_payload={})
    submitted: list[dict] = []
    _patch_chain(monkeypatch, submitted, STRANGER_PAYLOAD)

    r, _ = _drive_cross_chain(client, pid, "ait-side-1", STRANGER_PAYLOAD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed_on"] == [], f"empty-record stranger payload relayed: {body}"
    assert body["failed"] == ["ait-side-1"]
    assert submitted == []


def test_route_empty_record_empty_sealed_is_a_match(client: TestClient, test_database_path, monkeypatch) -> None:
    """Control: empty record + empty sealed — symmetric, nothing diverges,
    the execution relays."""
    pid = _create_proposal(client)
    _set_proposal_succeeded(test_database_path, pid, ["ait-side-1"], execution_payload={})
    submitted: list[dict] = []
    _patch_chain(monkeypatch, submitted, {})

    r, _ = _drive_cross_chain(client, pid, "ait-side-1", {})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed_on"] == ["ait-side-1"], body
    assert len(submitted) == 1


# ------------------------------------------------------- defect 3: a valueless
# parameter_change is refused at creation


def test_create_refuses_parameter_change_without_value(client: TestClient) -> None:
    """Audit way 2 root: a parameter_change naming no value anywhere —
    neither execution_payload.value nor proposal_value.new_value —
    canonicalizes to the empty payload that skips every check. Refuse it
    at creation."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "valueless",
            "description": "no value anywhere",
            "category": "general",
            "proposal_type": "parameter_change",
            "proposal_value": {"target_service": "market", "parameter_name": "some_param"},
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 400, f"valueless parameter_change accepted: {r.status_code} {r.text}"


def test_create_refuses_parameter_change_with_none_value(client: TestClient) -> None:
    """An explicit null is not a value."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "null-valued",
            "description": "explicit null",
            "category": "general",
            "proposal_type": "parameter_change",
            "execution_payload": {"parameter": "some_param", "value": None},
            "proposal_value": {"target_service": "market"},
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 400, f"null-valued parameter_change accepted: {r.status_code} {r.text}"


def test_create_accepts_parameter_change_with_new_value(client: TestClient) -> None:
    """Control: proposal_value.new_value resolves into the chain-contract
    value — a real parameter change still creates."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "valued",
            "description": "new_value present",
            "category": "general",
            "proposal_type": "parameter_change",
            "proposal_value": {"target_service": "market", "parameter_name": "some_param", "new_value": 42},
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 200, f"valued parameter_change refused: {r.status_code} {r.text}"


def test_create_accepts_parameter_change_with_zero_value(client: TestClient) -> None:
    """Control: zero is a value — a parameter change to 0 must create."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "zero-valued",
            "description": "zero is a value",
            "category": "general",
            "proposal_type": "parameter_change",
            "execution_payload": {"parameter": "some_param", "value": 0},
            "proposal_value": {"target_service": "market"},
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 200, f"zero-valued parameter_change refused: {r.status_code} {r.text}"


def test_create_accepts_general_without_value(client: TestClient) -> None:
    """Control: a record-only proposal type carries no parameter value by
    construction — nothing about this refusal applies to it."""
    pid = _create_proposal(client)
    assert pid
