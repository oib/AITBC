"""Pins for #4182: governance propagate / execute-cross-chain attach
client-signed per-chain txs.

Since #3255 the service relays only ``signed_txs[chain_id]`` entries whose
payload mirrors the proposal verbatim (+ ``execution_payload`` for v13
admission). These tests capture the posted body and verify each signed tx
the way the service does: self-directed from==to==proposer, payload fields
matching the proposal record, and a valid secp256k1 signature.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from eth_keys import keys
from eth_utils import keccak

pytest.importorskip("aitbc.crypto.signature_recovery", reason="signature checks need the crypto package")

from aitbc.crypto.signature_recovery import verify_signature  # noqa: E402

from aitbc_cli.commands import governance as gov_mod  # noqa: E402
from aitbc_cli.commands.governance import governance  # noqa: E402

PK = keys.PrivateKey(b"\x11" * 32)
ADDR = PK.public_key.to_checksum_address()
PRIV = (b"\x11" * 32).hex()

EXEC_PAYLOAD = {"action": "parameter_change", "fee_bps": 25}
SEALED_PROPOSAL = {"execution_payload": EXEC_PAYLOAD, "payload": {"execution_payload": EXEC_PAYLOAD}}
PROPOSAL = {
    "proposal_id": "prop_1",
    "proposer_id": ADDR,
    "title": "Tune fees",
    "description": "lower the fee",
    "proposal_type": "parameter_change",
    "proposal_value": {"target_chains": ["chain-a", "chain-b"], "fee_bps": 25},
    "chain_id": "ait-hub",
    "status": "succeeded",
    # #5194: the cross-chain builder refuses any sealed payload diverging
    # from the record — the harness models the consistent real world where
    # record == sealed by construction.
    "execution_payload": EXEC_PAYLOAD,
}


def _verify_tx(tx: dict) -> bool:
    signed = {k: v for k, v in tx.items() if k != "signature"}
    msg = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
    try:
        return verify_signature(keccak(msg), tx["signature"], ADDR)
    except (ValueError, TypeError):
        return False


def _service_client(captured: dict):
    client = MagicMock()

    def _get(path, params=None, **kw):
        if path == "/v1/governance/proposals/prop_1":
            return PROPOSAL
        raise AssertionError(f"unexpected service GET {path}")

    def _post(path, json=None, **kw):
        captured["path"], captured["json"] = path, json
        return {"propagated_to": ["chain-a"], "failed": []}

    client.get.side_effect = _get
    client.post.side_effect = _post
    return client


def _node_client():
    client = MagicMock()

    def _get(url, params=None, **kw):
        if "/rpc/account/" in url:
            return {"nonce": 7, "balance": 100}
        if "/rpc/governance/sealed-proposal/" in url:
            return SEALED_PROPOSAL
        raise AssertionError(f"unexpected node GET {url}")

    client.get.side_effect = _get
    return client


def _run(monkeypatch, captured, args):
    client = _service_client(captured)
    node = _node_client()
    monkeypatch.setattr(gov_mod, "_get_client", lambda ctx, url=None: client)
    monkeypatch.setattr(gov_mod, "_wallet_signer", lambda *a, **kw: (ADDR, PRIV))
    monkeypatch.setattr(gov_mod, "_governance_rpc", lambda ctx: (node, "ait-hub"))
    return CliRunner().invoke(governance, args)


@pytest.mark.unit
def test_propagate_attaches_signed_txs_per_chain(monkeypatch) -> None:
    captured: dict = {}
    result = _run(
        monkeypatch,
        captured,
        ["propagate", "--proposal-id", "prop_1", "--target-chains", "chain-a,chain-b", "--wallet", "w1"],
    )
    assert result.exit_code == 0, result.output
    body = captured["json"]
    assert body["caller_address"] == ADDR
    signed_txs = body["signed_txs"]
    assert set(signed_txs) == {"chain-a", "chain-b"}
    for chain_id, tx in signed_txs.items():
        assert tx["type"] == "GOVERNANCE_PROPOSE"
        assert tx["from"] == ADDR and tx["to"] == ADDR
        assert tx["chain_id"] == chain_id
        assert tx["nonce"] == 7
        payload = tx["payload"]
        # _verify_cross_chain_payload fields, verbatim from the record.
        assert payload["proposal_id"] == "prop_1"
        assert payload["proposer"] == ADDR
        assert payload["title"] == "Tune fees"
        assert payload["description"] == "lower the fee"
        assert payload["proposal_type"] == "parameter_change"
        assert payload["parameters"] == PROPOSAL["proposal_value"]
        assert payload["execution_payload"] == EXEC_PAYLOAD
        assert payload["chain_id"] == chain_id
        assert _verify_tx(tx)
    # The call-envelope signature covers signed_txs (exclude_unset dump).
    unsigned = {k: v for k, v in body.items() if k != "signature"}
    msg = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    assert verify_signature(keccak(msg), body["signature"], ADDR)


@pytest.mark.unit
def test_execute_cross_chain_attaches_signed_executes(monkeypatch) -> None:
    captured: dict = {}
    result = _run(
        monkeypatch,
        captured,
        ["execute-cross-chain", "--proposal-id", "prop_1", "--wallet", "w1"],
    )
    assert result.exit_code == 0, result.output
    body = captured["json"]
    signed_txs = body["signed_txs"]
    # proposal_value.target_chains drives the fan-out.
    assert set(signed_txs) == {"chain-a", "chain-b"}
    for chain_id, tx in signed_txs.items():
        assert tx["type"] == "GOVERNANCE_EXECUTE"
        assert tx["from"] == ADDR and tx["to"] == ADDR
        payload = tx["payload"]
        assert payload["proposal_id"] == "prop_1"
        assert payload["executor"] == ADDR
        assert payload["execution_payload"] == EXEC_PAYLOAD
        assert payload["chain_id"] == chain_id
        assert _verify_tx(tx)


@pytest.mark.unit
def test_execute_cross_chain_skips_unsealed_chain(monkeypatch) -> None:
    captured: dict = {}

    def _get(url, params=None, **kw):
        if "/rpc/account/" in url:
            return {"nonce": 3}
        if url.endswith("/chain-b") or "chain-b" in str(params or {}):
            raise gov_mod.NetworkError("404")
        return SEALED_PROPOSAL

    client = _service_client(captured)
    node = MagicMock()
    node.get.side_effect = _get
    monkeypatch.setattr(gov_mod, "_get_client", lambda ctx, url=None: client)
    monkeypatch.setattr(gov_mod, "_wallet_signer", lambda *a, **kw: (ADDR, PRIV))
    monkeypatch.setattr(gov_mod, "_governance_rpc", lambda ctx: (node, "ait-hub"))
    result = CliRunner().invoke(governance, ["execute-cross-chain", "--proposal-id", "prop_1", "--wallet", "w1"])
    assert result.exit_code == 0, result.output
    signed_txs = captured["json"]["signed_txs"]
    assert set(signed_txs) == {"chain-a"}


@pytest.mark.unit
def test_propagate_refuses_wallet_mismatch(monkeypatch) -> None:
    captured: dict = {}
    other = keys.PrivateKey(b"\x22" * 32).public_key.to_checksum_address()
    client = _service_client(captured)
    node = _node_client()
    monkeypatch.setattr(gov_mod, "_get_client", lambda ctx, url=None: client)
    monkeypatch.setattr(gov_mod, "_wallet_signer", lambda *a, **kw: (other, PRIV))
    monkeypatch.setattr(gov_mod, "_governance_rpc", lambda ctx: (node, "ait-hub"))
    result = CliRunner().invoke(
        governance,
        ["propagate", "--proposal-id", "prop_1", "--target-chains", "chain-a", "--wallet", "w1"],
    )
    assert result.exit_code != 0
    assert "proposer_id" in result.output
    assert "json" not in captured  # nothing posted
