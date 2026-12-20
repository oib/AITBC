"""#4938 PLAYER-G3-STORE-HEADER-OVERWRITES-SIG-1 — CLI pins.

``store-header`` used to sign ``{chain_id, height, hash, parent_hash=0x00…,
proposer=<admin>, state_root}`` — a message that never matches the canonical
header preimage — and the node stored the resulting unverifiable signature
over the block's real one, stranding every pending lock anchored at that
height. The unsigned proof already carries the sealed block's consensus
signature as ``proposer_signature``; ``sign-proof`` now preserves it as
``block_signature`` and ``store-header`` stores it verbatim alongside the
proof's real header fields.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest
from click.testing import CliRunner

import aitbc_cli.commands.bridge as bridge_mod
from aitbc_cli.commands.bridge import sign_proof, store_header
from aitbc_cli.commands.bridge._helpers import _derive_address

VALIDATOR_KEY = "0x" + "11" * 32
ADMIN_KEY = "0x" + "22" * 32
BLOCK_SIGNER_KEY = "0x" + "33" * 32
ADMIN_ADDR = _derive_address(ADMIN_KEY)
BLOCK_PROPOSER = _derive_address(BLOCK_SIGNER_KEY)


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def env_keys(monkeypatch):
    monkeypatch.setenv("AITBC_BRIDGE_PRIVATE_KEYS", VALIDATOR_KEY)
    monkeypatch.setenv("AITBC_BRIDGE_ADMIN_PRIVATE_KEY", ADMIN_KEY)


@pytest.fixture
def client():
    c = mock.Mock()
    c.__aenter__ = mock.AsyncMock(return_value=c)
    c.__aexit__ = mock.AsyncMock(return_value=None)
    c.store_block_header = mock.AsyncMock(return_value={"stored": True})
    return c


@pytest.fixture
def node_info():
    resp = mock.Mock()
    resp.json.return_value = {"node_id": "node-test-1", "chain_id": "aitbc-test-1"}
    with mock.patch("httpx.get", return_value=resp):
        yield


def _proof(**overrides) -> dict:
    doc = {
        "chain_id": "aitbc-test-1",
        "block_height": 1902,
        "block_hash": "0x" + "ab" * 32,
        "parent_hash": "0x" + "cd" * 32,
        "proposer": BLOCK_PROPOSER,
        "state_root": "0x" + "ef" * 32,
        "bridge_state_root": "0x" + "12" * 32,
        "proposer_signature": "0x" + "aa" * 65,
        "validator_signatures": ["0x" + "bb" * 65],
    }
    doc.update(overrides)
    return doc


def _write(tmp_path, doc, name="proof.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc))
    return str(path)


def _payload(client) -> dict:
    payload: dict = client.store_block_header.await_args.args[0]
    return payload


def _signed_proof_file(runner, tmp_path, env_keys):
    """Run the S22 leg-16 shape: proof -> sign-proof -> signed proof file."""
    proof_file = _write(tmp_path, _proof())
    out = tmp_path / "signed.json"
    result = runner.invoke(
        sign_proof,
        obj={"output_format": "table"},
        args=["--proof-file", proof_file, "--output", str(out)],
    )
    assert result.exit_code == 0, result.output
    return str(out)


class TestSignProofPreservesBlockSignature:
    def test_original_proposer_signature_saved_as_block_signature(self, runner, tmp_path, env_keys):
        proof_file = _write(tmp_path, _proof())
        result = runner.invoke(
            sign_proof,
            obj={"output_format": "table"},
            args=["--proof-file", proof_file, "--output", str(tmp_path / "signed.json")],
        )
        assert result.exit_code == 0, result.output
        signed = json.loads((tmp_path / "signed.json").read_text())
        # The sealed block's consensus signature survives for store-header.
        assert signed["block_signature"] == "0x" + "aa" * 65
        # proposer_signature is now a fresh proof-payload signature instead.
        assert signed["proposer_signature"] != "0x" + "aa" * 65
        assert signed["proposer_signature"].startswith("0x")

    def test_rerun_does_not_overwrite_preserved_block_signature(self, runner, tmp_path, env_keys):
        first = _write(tmp_path, _proof(), "p1.json")
        runner.invoke(
            sign_proof,
            obj={"output_format": "table"},
            args=["--proof-file", first, "--output", str(tmp_path / "s1.json")],
        )
        second = runner.invoke(
            sign_proof,
            obj={"output_format": "table"},
            args=["--proof-file", str(tmp_path / "s1.json"), "--output", str(tmp_path / "s2.json")],
        )
        assert second.exit_code == 0, second.output
        assert json.loads((tmp_path / "s2.json").read_text())["block_signature"] == "0x" + "aa" * 65


class TestStoreHeaderUsesRealHeader:
    def test_block_signature_and_real_fields_are_stored(self, runner, tmp_path, env_keys, client, node_info):
        """S22 legs 16→17 end to end: the signed proof's preserved block
        signature and real header fields are what hits the wire."""
        proof_file = _signed_proof_file(runner, tmp_path, env_keys)
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(
                store_header,
                obj={"output_format": "table"},
                args=["--proof-file", proof_file, "--rpc-url", "http://tgt:8202/rpc"],
            )
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        # The signature stored is the sealed block's own — not a fresh
        # signature over a fabricated message.
        assert payload["signature"] == "0x" + "aa" * 65
        assert payload["proposer"] == BLOCK_PROPOSER
        assert payload["parent_hash"] == "0x" + "cd" * 32
        assert payload["bridge_state_root"] == "0x" + "12" * 32
        assert payload["height"] == 1902

    def test_block_signature_without_proposer_aborts(self, runner, tmp_path, env_keys, client, node_info):
        doc = _proof(block_signature="0x" + "aa" * 65)
        del doc["proposer"]
        proof_file = _write(tmp_path, doc)
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(
                store_header,
                obj={"output_format": "table"},
                args=["--proof-file", proof_file, "--rpc-url", "http://tgt:8202/rpc"],
            )
        assert result.exit_code != 0
        assert "block_signature" in result.output or "proposer" in result.output
        assert "Traceback" not in result.output
        client.store_block_header.assert_not_awaited()

    def test_legacy_proof_without_block_signature_resigns_canonical_message(
        self, runner, tmp_path, env_keys, client, node_info
    ):
        """Pre-#4938 proof files have no block_signature: the fallback signs
        the canonical 7-field header message (incl. bridge_state_root), so
        the signature recovers the admin — not a foreign address."""
        doc = _proof()
        doc.pop("block_signature", None)
        del doc["proposer_signature"]
        del doc["validator_signatures"]
        proof_file = _write(tmp_path, doc)
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(
                store_header,
                obj={"output_format": "table"},
                args=["--proof-file", proof_file, "--rpc-url", "http://tgt:8202/rpc"],
            )
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        assert payload["signature"] != "0x" + "aa" * 65
        # Real fields still ride along.
        assert payload["parent_hash"] == "0x" + "cd" * 32
        assert payload["bridge_state_root"] == "0x" + "12" * 32
        # The fallback signature recovers the admin over the canonical
        # header message — verifiable whenever the admin is a validator.
        from aitbc.bridge import build_verification_message
        from aitbc.bridge.types import BridgeBlockHeader as VerificationHeader
        from aitbc.crypto.crypto import recover_signer

        message = build_verification_message(
            VerificationHeader(
                chain_id=payload["chain_id"],
                height=payload["height"],
                hash=payload["hash"],
                parent_hash=payload["parent_hash"],
                proposer=payload["proposer"],
                state_root=payload["state_root"],
                bridge_state_root=payload["bridge_state_root"],
            )
        )
        assert recover_signer(message, payload["signature"]) == ADMIN_ADDR
