"""#4433: a post-send submit failure is an UNKNOWN outcome, not a failure.

``wallet send`` and the other ``POST /rpc/transaction`` sites used to abort
with "Error submitting transaction" and no hash — while the node may have
mempool-accepted the tx. A retry then signs a NEW nonce (the pending-floor
lookahead skips past the in-flight tx) and pays twice. The shared
``submit_signed_tx`` helper prints the precomputed canonical hash plus an
outcome-unknown line; the seal-timeout hint no longer claims "a retry
reuses the nonce".
"""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from aitbc.exceptions import AmbiguousRequestError, NetworkError

from aitbc_cli.commands.wallet import wallet
from aitbc_cli.commands.wallet import basic as basic_mod
from aitbc_cli.utils import tx_submit
from aitbc_cli.utils.error_handling import CLIError


def _tx() -> dict:
    return {
        "type": "TRANSFER",
        "chain_id": "ait-test",
        "from": "0x" + "11" * 20,
        "to": "0x" + "22" * 20,
        "amount": 1000,
        "fee": 10,
        "nonce": 7,
        "payload": {"to": "0x" + "22" * 20, "amount": 1000},
        "signature": "0x" + "ab" * 65,
    }


class _Client:
    """AITBCHTTPClient stand-in scripted per test."""

    def __init__(self, post_exc=None, post_result=None):
        self._post_exc = post_exc
        self._post_result = post_result if post_result is not None else {"transaction_hash": "0xhash"}

    def post(self, endpoint, json=None, **kwargs):
        assert endpoint == "/rpc/transaction"
        if self._post_exc is not None:
            raise self._post_exc
        return self._post_result


# ------------------------------------------------------- canonical hash


def test_canonical_tx_hash_matches_node_formula():
    """sha256 over canonical JSON — identical to mempool.add's compute_tx_hash."""
    tx = _tx()
    canonical = json.dumps(tx, sort_keys=True, separators=(",", ":")).encode()
    assert tx_submit.canonical_tx_hash(tx) == "0x" + hashlib.sha256(canonical).hexdigest()


# ------------------------------------------------------- helper behavior


def test_ambiguous_submit_aborts_with_hash_and_unknown_line():
    tx = _tx()
    expected = tx_submit.canonical_tx_hash(tx)
    with pytest.raises(CLIError) as ei:
        tx_submit.submit_signed_tx(None, _Client(post_exc=AmbiguousRequestError("read timed out")), tx)
    msg = str(ei.value)
    assert expected in msg
    assert "outcome unknown" in msg
    assert "NEW nonce" in msg
    assert f"aitbc transactions status {expected}" in msg


def test_definite_network_error_propagates_for_caller_message():
    """A pre-send/4xx NetworkError is NOT ambiguous — the caller keeps its
    own refusal message instead of the unknown-outcome abort."""
    with pytest.raises(NetworkError):
        tx_submit.submit_signed_tx(None, _Client(post_exc=NetworkError("connection refused")), _tx())


def test_200_without_hash_is_ambiguous():
    """A 200 carrying no transaction_hash may still have admitted the tx."""
    with pytest.raises(CLIError) as ei:
        tx_submit.submit_signed_tx(None, _Client(post_result={}), _tx())
    assert "outcome unknown" in str(ei.value)


def test_success_returns_response():
    result = tx_submit.submit_signed_tx(None, _Client(), _tx())
    assert result["transaction_hash"] == "0xhash"


# ------------------------------------------------- wallet send end-to-end


def _write_wallet(tmp_path: Path) -> Path:
    wallet_file = tmp_path / "testwallet.json"
    wallet_file.write_text(
        json.dumps(
            {
                "address": "0x08aB1234567890abcdef1234567890abcdef1234",
                "private_key": "0x" + "11" * 32,
                "encrypted": False,
            }
        )
    )
    return wallet_file


class _SendClient:
    """GET lookups succeed; POST /rpc/transaction raises the scripted error."""

    instances: list["_SendClient"] = []

    def __init__(self, base_url: str = "", **kwargs):
        self.posts: list[dict] = []
        _SendClient.instances.append(self)

    def get(self, endpoint: str, **kwargs):
        return {"nonce": 7}

    def post(self, endpoint: str, json=None, **kwargs):
        self.posts.append(json)
        raise AmbiguousRequestError("Read timed out")


def test_wallet_send_ambiguous_submit_reports_hash_not_failure(tmp_path, monkeypatch):
    """The audit repro: post-send timeout must print the signed hash and an
    outcome-unknown line — never a bare 'Error submitting transaction'."""
    import aitbc_cli.utils.chain_id as chain_id_mod

    wallet_file = _write_wallet(tmp_path)
    monkeypatch.delenv("CHAIN_ID", raising=False)

    def _chain(rpc_url, override=None, timeout=5, *, strict=False):
        return override or "ait-test"

    _SendClient.instances = []
    runner = CliRunner()
    with (
        patch.object(chain_id_mod, "get_chain_id", side_effect=_chain),
        patch.object(basic_mod, "AITBCHTTPClient", _SendClient),
    ):
        result = runner.invoke(
            wallet,
            [
                "--wallet-path",
                str(wallet_file),
                "send",
                "--to-address",
                "0x1234567890abcdef1234567890abcdef12345678",
                "--amount",
                "1",
                "--rpc-url",
                "http://127.0.0.1:9",
            ],
            obj={},
        )
    assert result.exit_code != 0
    out = result.output
    assert "outcome unknown" in out
    assert "0x" in out
    assert "NEW nonce" in out
    assert "Error submitting transaction" not in out
    # The signed body was actually POSTed — the hash printed is computable
    # from it (the helper hashed the exact dict sent).
    assert len(_SendClient.instances[-1].posts) == 1
