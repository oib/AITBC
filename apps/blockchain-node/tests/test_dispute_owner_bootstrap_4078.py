"""Tests for #4078: dispute contract owner bootstrap via AITBC_DISPUTE_OWNER.

``set_owner`` had no production caller — only tests invoked it — so
``authorize_arbitrator``/``revoke_arbitrator`` permanently answered
"Contract owner not set" and owner-granted arbitrators were dead code.
The env var now seeds ``_owner`` on every state load while no owner is
persisted; the next transaction writes it to ``disputes.json``.
"""

from __future__ import annotations

import json

import pytest
from eth_keys import keys
from eth_utils import keccak, to_checksum_address

from aitbc_chain.contracts.dispute_resolution import DisputeResolutionContract

ARB = to_checksum_address("0x" + "aa" * 20)
OWNER_KEY = keys.PrivateKey(b"\x07" * 32)
OWNER_ADDR = OWNER_KEY.public_key.to_checksum_address()
OTHER_KEY = keys.PrivateKey(b"\x09" * 32)
OTHER_ADDR = OTHER_KEY.public_key.to_checksum_address()


def _sign(priv_key, message_data: dict) -> str:
    message = json.dumps(message_data, sort_keys=True, separators=(",", ":")).encode()
    return priv_key.sign_msg_hash(keccak(message)).to_hex()


def _auth_sig(priv_key, arbitrator_address: str, reputation_score: int = 90) -> str:
    return _sign(
        priv_key,
        {
            "action": "authorize_arbitrator",
            "arbitrator_address": arbitrator_address,
            "reputation_score": reputation_score,
        },
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AITBC_DISPUTE_OWNER", raising=False)
    monkeypatch.delenv("AITBC_DISPUTE_ARBITRATORS", raising=False)
    monkeypatch.delenv("AITBC_DISPUTE_STATE_FILE", raising=False)


def _contract(tmp_path, name="disputes.json"):
    return DisputeResolutionContract(state_path=tmp_path / name)


def test_env_owner_makes_authorize_reachable(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DISPUTE_OWNER", OWNER_ADDR)
    c = _contract(tmp_path)
    result = c.authorize_arbitrator(ARB, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, ARB))
    assert result["success"] is True
    assert c.arbitrators[ARB] == 90


def test_env_owner_persists_and_env_removal_keeps_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DISPUTE_OWNER", OWNER_ADDR)
    c = _contract(tmp_path)
    c.authorize_arbitrator(ARB, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, ARB))
    on_disk = json.loads((tmp_path / "disputes.json").read_text())
    assert on_disk["owner"] == OWNER_ADDR.lower()

    # Env removed + fresh contract: the persisted owner still authorizes.
    monkeypatch.delenv("AITBC_DISPUTE_OWNER")
    c2 = _contract(tmp_path)
    result = c2.authorize_arbitrator(
        to_checksum_address("0x" + "bb" * 20), 80, OWNER_ADDR, _auth_sig(OWNER_KEY, to_checksum_address("0x" + "bb" * 20), 80)
    )
    assert result["success"] is True


def test_persisted_owner_wins_over_env(tmp_path, monkeypatch):
    c = _contract(tmp_path)
    c.set_owner(OTHER_ADDR)
    c.authorize_arbitrator(ARB, 90, OTHER_ADDR, _auth_sig(OTHER_KEY, ARB))

    # A different env owner must not displace the persisted one.
    monkeypatch.setenv("AITBC_DISPUTE_OWNER", OWNER_ADDR)
    c2 = _contract(tmp_path)
    assert c2._owner == OTHER_ADDR.lower()
    result = c2.authorize_arbitrator(
        to_checksum_address("0x" + "bb" * 20), 80, OWNER_ADDR, _auth_sig(OWNER_KEY, to_checksum_address("0x" + "bb" * 20), 80)
    )
    assert result["success"] is False
    assert result["message"] == "Not contract owner"


def test_malformed_env_owner_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DISPUTE_OWNER", "not-an-address")
    c = _contract(tmp_path)
    assert c._owner is None
    result = c.authorize_arbitrator(ARB, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, ARB))
    assert result["success"] is False
    assert result["message"] == "Contract owner not set"


def test_no_env_no_owner_still_reports_unset(tmp_path):
    c = _contract(tmp_path)
    result = c.authorize_arbitrator(ARB, 90, OWNER_ADDR, _auth_sig(OWNER_KEY, ARB))
    assert result["success"] is False
    assert result["message"] == "Contract owner not set"
