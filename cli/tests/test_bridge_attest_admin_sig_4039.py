"""CLI-BRIDGE-ATTEST-ADMIN-SIG-1 (#4039) — attest/ingest-header send the admin signature.

Since #836 ``POST /bridge/block-headers`` unconditionally requires
``admin_address`` + ``admin_signature`` plus the replay-guard fields
(``issued_at``, ``nonce``, ``target_chain_id``/``target_node_id``). Only
``store-header`` and ``register-validator`` sent them — ``attest`` and
``ingest-header`` 403'd on every call (S22 legs 13-14). These tests pin that
all three header commands now send the identical admin-signed contract, with
the signature actually recovering to the configured admin address.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest
from click.testing import CliRunner
from eth_keys import keys

import aitbc_cli.commands.bridge as bridge_mod
import aitbc_cli.commands.bridge._proofs as proofs_mod
from aitbc_cli.commands.bridge import attest, ingest_header, store_header
from aitbc_cli.commands.bridge._helpers import _admin_signed_header_payload, _canonical_hash, _derive_address

VALIDATOR_KEY = "0x" + "11" * 32
ADMIN_KEY = "0x" + "22" * 32
ADMIN_ADDR = _derive_address(ADMIN_KEY)
VALIDATOR_ADDR = _derive_address(VALIDATOR_KEY)


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def env_keys(monkeypatch):
    monkeypatch.setenv("AITBC_BRIDGE_PRIVATE_KEY", VALIDATOR_KEY)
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
    """The /network-info probe the admin wrapper uses for target_* fields."""
    resp = mock.Mock()
    resp.json.return_value = {"node_id": "node-test-1", "chain_id": "aitbc-test-1"}
    with mock.patch("httpx.get", return_value=resp):
        yield


def _payload(client) -> dict:
    payload: dict = client.store_block_header.await_args.args[0]
    return payload


def _assert_admin_contract(payload: dict) -> None:
    assert payload["admin_address"] == ADMIN_ADDR
    assert payload["target_chain_id"] == "aitbc-test-1"
    assert payload["target_node_id"] == "node-test-1"
    assert payload["issued_at"] and payload["nonce"]
    assert payload["confirmation_count"] == 0
    assert payload["finality_confirmed"] is False
    sig = payload["admin_signature"]
    assert sig.startswith("0x") and len(sig) == 132
    # The signature must verify over the exact payload sent, minus itself.
    sign_payload = {k: v for k, v in payload.items() if k != "admin_signature"}
    recovered = (
        keys.Signature(bytes.fromhex(sig.removeprefix("0x")))
        .recover_public_key_from_msg_hash(_canonical_hash(sign_payload))
        .to_checksum_address()
    )
    assert recovered == ADMIN_ADDR


class TestAttestAdminSignature:
    def test_header_file_path_sends_admin_contract(self, runner, tmp_path, env_keys, client, node_info):
        header = {
            "chain_id": "aitbc-test-1",
            "height": 20380,
            "hash": "0x" + "ab" * 32,
            "parent_hash": "0x" + "00" * 32,
            "state_root": "0x" + "cd" * 32,
        }
        header_file = tmp_path / "header.json"
        header_file.write_text(json.dumps(header))
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(attest, obj={"output_format": "table"}, args=["--header-file", str(header_file)])
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        _assert_admin_contract(payload)
        # The validator signature still rides along as the block signature.
        assert payload["proposer"] == VALIDATOR_ADDR
        assert payload["signature"].startswith("0x")

    def test_source_rpc_path_sends_admin_contract(self, runner, env_keys, client, node_info):
        fetched = {
            "chain_id": "aitbc-test-1",
            "height": 20380,
            "hash": "0x" + "ef" * 32,
            "parent_hash": "0x" + "00" * 32,
            "state_root": "0x" + "12" * 32,
        }
        with (
            mock.patch.object(proofs_mod, "_fetch_block_header", new=mock.AsyncMock(return_value=fetched)),
            mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client),
        ):
            result = runner.invoke(
                attest,
                obj={"output_format": "table"},
                args=["--source-rpc", "http://src:8202/rpc", "--height", "20380", "--chain-id", "aitbc-test-1"],
            )
        assert result.exit_code == 0, result.output
        _assert_admin_contract(_payload(client))

    def test_missing_admin_key_aborts_cleanly(self, runner, tmp_path, monkeypatch, client, node_info):
        monkeypatch.setenv("AITBC_BRIDGE_PRIVATE_KEY", VALIDATOR_KEY)
        monkeypatch.delenv("AITBC_BRIDGE_ADMIN_PRIVATE_KEY", raising=False)
        header_file = tmp_path / "header.json"
        header_file.write_text(json.dumps({"chain_id": "c", "height": 1, "hash": "0x" + "ab" * 32}))
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(attest, obj={"output_format": "table"}, args=["--header-file", str(header_file)])
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        client.store_block_header.assert_not_awaited()


class TestIngestHeaderAdminSignature:
    def test_ingest_sends_admin_contract(self, runner, env_keys, client, node_info):
        fetched = {
            "chain_id": "src-chain",
            "height": 20380,
            "hash": "0x" + "ef" * 32,
            "parent_hash": "0x" + "00" * 32,
            "proposer": "0x" + "99" * 20,
            "state_root": "0x" + "12" * 32,
            "signature": "0xsrcsig",
        }
        with (
            mock.patch.object(proofs_mod, "_fetch_block_header", new=mock.AsyncMock(return_value=fetched)),
            mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client),
        ):
            result = runner.invoke(
                ingest_header,
                obj={"output_format": "table"},
                args=["--source-rpc", "http://src:8202/rpc", "--target-rpc", "http://tgt:8202/rpc", "--height", "20380"],
            )
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        _assert_admin_contract(payload)
        # No --re-sign: the source block signature is preserved, not replaced.
        assert payload["signature"] == "0xsrcsig"
        assert payload["proposer"] == "0x" + "99" * 20

    def test_ingest_re_sign_still_admin_wrapped(self, runner, env_keys, client, node_info):
        fetched = {
            "chain_id": "src-chain",
            "height": 20380,
            "hash": "0x" + "ef" * 32,
            "parent_hash": "0x" + "00" * 32,
            "proposer": "0x" + "99" * 20,
            "state_root": "0x" + "12" * 32,
        }
        with (
            mock.patch.object(proofs_mod, "_fetch_block_header", new=mock.AsyncMock(return_value=fetched)),
            mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client),
        ):
            result = runner.invoke(
                ingest_header,
                obj={"output_format": "table"},
                args=[
                    "--source-rpc",
                    "http://src:8202/rpc",
                    "--target-rpc",
                    "http://tgt:8202/rpc",
                    "--height",
                    "20380",
                    "--re-sign",
                ],
            )
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        _assert_admin_contract(payload)
        assert payload["proposer"] == VALIDATOR_ADDR
        assert payload["signature"].startswith("0x") and payload["signature"] != "0xsrcsig"


class TestStoreHeaderUnchanged:
    def test_store_header_still_sends_admin_contract(self, runner, tmp_path, env_keys, client, node_info):
        """The shared-helper refactor must not change store-header's payload."""
        proof = {
            "chain_id": "ait-mainnet",
            "block_height": 100,
            "block_hash": "0x" + "ab" * 32,
            "state_root": "0x" + "cd" * 32,
        }
        proof_file = tmp_path / "proof.json"
        proof_file.write_text(json.dumps(proof))
        with mock.patch.object(bridge_mod, "_get_bridge_client", return_value=client):
            result = runner.invoke(
                store_header,
                obj={"output_format": "table"},
                args=["--proof-file", str(proof_file), "--rpc-url", "http://tgt:8202/rpc"],
            )
        assert result.exit_code == 0, result.output
        payload = _payload(client)
        _assert_admin_contract(payload)
        assert payload["height"] == 100
        assert payload["hash"] == "0x" + "ab" * 32
        assert payload["signature"].startswith("0x")


class TestAdminSignedHeaderPayload:
    def test_adds_pydantic_defaults_and_drops_none_optionals(self, node_info):
        payload = _admin_signed_header_payload(
            {
                "chain_id": "aitbc-test-1",
                "height": 20380,
                "hash": "0x" + "ef" * 32,
                "parent_hash": None,
                "proposer": "0x" + "99" * 20,
                "state_root": "0x" + "12" * 32,
                "bridge_state_root": None,
                "signature": None,
            },
            "http://tgt:8202/rpc",
            ADMIN_KEY,
            None,
        )
        assert payload["confirmation_count"] == 0
        assert payload["finality_confirmed"] is False
        assert "parent_hash" not in payload
        assert "bridge_state_root" not in payload
        assert "signature" not in payload
        sign_payload = {k: v for k, v in payload.items() if k != "admin_signature"}
        recovered = (
            keys.Signature(bytes.fromhex(payload["admin_signature"].removeprefix("0x")))
            .recover_public_key_from_msg_hash(_canonical_hash(sign_payload))
            .to_checksum_address()
        )
        assert recovered == ADMIN_ADDR

    def test_preserves_explicit_confirmation_fields(self, node_info):
        payload = _admin_signed_header_payload(
            {
                "chain_id": "aitbc-test-1",
                "height": 20380,
                "hash": "0x" + "ef" * 32,
                "proposer": "0x" + "99" * 20,
                "state_root": "0x" + "12" * 32,
                "confirmation_count": 3,
                "finality_confirmed": True,
            },
            "http://tgt:8202/rpc",
            ADMIN_KEY,
            None,
        )
        assert payload["confirmation_count"] == 3
        assert payload["finality_confirmed"] is True
