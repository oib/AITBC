"""PLAYER-G3-AGENT-MSG-UNSUPPORTED-CIPHER-1 (#4916) +
PLAYER-G3-AGENT-MESSAGE-TX-SHAPE-1 (#4927):
``aitbc operations agent message --wallet <name>`` must load an
*unencrypted* file wallet AND submit a transaction the node accepts.

Game 3 S64: ``user2`` is an unencrypted sandbox wallet that every other
command signs with fine. The old command called
``utils.wallet.decrypt_private_key`` unconditionally — a helper that only
understands encrypted keystore formats — so a plain-string
``private_key`` fell through to "Unsupported cipher" (#4916). After that
was fixed the submit still failed: the transaction carried no top-level
``to``/``amount`` (RPC 422) and was signed with Ed25519 over non-canonical
JSON, neither of which the node's secp256k1 verifier accepts (#4927).

The command now delegates key loading, nonce resolution, canonical-JSON
secp256k1 signing and submission to the same ``transactions`` helpers
``transactions send`` uses, as a zero-value ``MESSAGE`` record.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from eth_keys import keys as eth_keys_keys

# EIP-55 checksum of PrivateKey(0x22 * 32) — validate_address rejects
# mixed-case literals with a bad checksum.
PROVIDER_KEY = eth_keys_keys.PrivateKey(b"\x22" * 32)
PROVIDER = PROVIDER_KEY.public_key.to_checksum_address()
# 32-byte secp256k1 scalar — eth_keys.PrivateKey accepts any 32 bytes < n.
KEY_HEX = "ab" * 32
# The wallet file's `address` must be the key's real derived address — the
# chain verifier recovers the signer from the signature and compares it to
# `from`, so a mismatched pair seals nothing.
ACCOUNT = eth_keys_keys.PrivateKey(bytes.fromhex(KEY_HEX)).public_key.to_checksum_address()

MESSAGE_ARGS = [
    "agent",
    "message",
    "--agent",
    PROVIDER,
    "--message",
    "hello",
    "--wallet",
    "user2",
]


@pytest.fixture
def runner():
    return CliRunner()


def _invoke(runner, tmp_path, wallet_data: dict, extra_env=None):
    """Drive `operations agent message` against a file wallet + mock submit."""
    (tmp_path / "user2.json").write_text(json.dumps(wallet_data))
    submit = MagicMock(return_value={"transaction_hash": "0xtx"})
    env = {"AITBC_WALLET_DIR": str(tmp_path), "CHAIN_ID": "ait-test-1"}
    if extra_env:
        env.update(extra_env)
    from aitbc_cli.commands.operations import operations

    with (
        patch.dict("os.environ", env),
        patch("aitbc_cli.commands.transactions._resolve_next_nonce", return_value=7),
        patch("aitbc_cli.commands.transactions._submit_signed_transaction", submit),
    ):
        result = runner.invoke(operations, MESSAGE_ARGS, obj={"output_format": "table"})
    return result, submit


def _all_output(result) -> str:
    return f"{result.output}{getattr(result, 'stderr', '') or ''}"


def _sent_tx(submit) -> dict:
    """The transaction dict handed to the shared submit helper."""
    tx = submit.call_args.args[1]
    assert isinstance(tx, dict)
    return tx


@pytest.mark.unit
def test_unencrypted_wallet_signs_and_sends(runner, tmp_path):
    """The player's repro: plain-string private_key, no encrypted flag —
    the command must sign and submit, not die on 'Unsupported cipher'."""
    result, submit = _invoke(runner, tmp_path, {"address": ACCOUNT, "private_key": KEY_HEX})

    out = _all_output(result)
    assert result.exit_code == 0, out
    assert "Unsupported cipher" not in out
    assert "Message sent successfully" in out
    tx = _sent_tx(submit)
    assert tx["from"] == ACCOUNT
    assert tx["signature"]


@pytest.mark.unit
def test_unencrypted_wallet_with_0x_prefix_signs(runner, tmp_path):
    """0x-prefixed plaintext keys are stripped before fromhex — same
    tolerance `transactions send` has."""
    result, submit = _invoke(runner, tmp_path, {"address": ACCOUNT, "private_key": "0x" + KEY_HEX})

    out = _all_output(result)
    assert result.exit_code == 0, out
    assert "Unsupported cipher" not in out
    assert submit.called


@pytest.mark.unit
def test_encrypted_wallet_still_decrypts(runner, tmp_path):
    """Control: an encrypted wallet (private_key dict + encrypted flag)
    still routes through the shared decrypt path — the unencrypted
    shortcut must not swallow the encrypted path."""
    wallet = {"address": ACCOUNT, "encrypted": True, "private_key": {"encrypted_data": "x"}}
    (tmp_path / "user2.json").write_text(json.dumps(wallet))
    submit = MagicMock(return_value={"transaction_hash": "0xtx"})
    decrypt = MagicMock(return_value=KEY_HEX)
    from aitbc_cli.commands.operations import operations

    with (
        patch.dict(
            "os.environ",
            {"AITBC_WALLET_DIR": str(tmp_path), "CHAIN_ID": "ait-test-1", "AITBC_WALLET_PASSWORD": "pw"},
        ),
        patch("aitbc_cli.commands.transactions._resolve_next_nonce", return_value=7),
        patch("aitbc_cli.commands.transactions._submit_signed_transaction", submit),
        patch("aitbc_cli.commands.transactions.decrypt_private_key", decrypt),
    ):
        result = runner.invoke(operations, MESSAGE_ARGS, obj={"output_format": "table"})

    out = _all_output(result)
    assert result.exit_code == 0, out
    decrypt.assert_called_once()
    assert submit.called


@pytest.mark.unit
def test_submitted_tx_has_the_shape_the_node_requires(runner, tmp_path):
    """#4927 pin: the RPC refused the old payload-only shape with
    ``422 to: Field required; amount: Field required`` and would have
    refused the Ed25519 signature next. The submitted dict must carry
    every field ``_build_signed_transaction`` emits for `transactions
    send`, and the signature must verify under the chain's own rule —
    secp256k1 recovery over keccak(canonical JSON)."""
    from eth_utils import keccak

    from aitbc.crypto.signature_recovery import verify_signature

    result, submit = _invoke(runner, tmp_path, {"address": ACCOUNT, "private_key": KEY_HEX})
    out = _all_output(result)
    assert result.exit_code == 0, out

    tx = _sent_tx(submit)
    # Intake-required top-level fields the old tx lacked.
    assert tx["to"] == PROVIDER
    assert tx["amount"] == 0
    assert tx["fee"] > 0
    assert tx["type"] == "MESSAGE"
    assert tx["chain_id"] == "ait-test-1"
    assert tx["nonce"] == 7
    assert tx["payload"]["recipient"] == PROVIDER
    assert tx["payload"]["message"] == "hello"
    # The model merges to/amount into the payload before hashing.
    assert tx["payload"]["to"] == PROVIDER

    # Chain-side verification, mirrored from
    # aitbc_chain.rpc.utils.verify_transaction_signature: keccak256 of the
    # canonical JSON of every field except signature/sig/tx_hash/value.
    unsigned = {k: v for k, v in tx.items() if k not in ("signature", "sig", "tx_hash", "value")}
    message = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    assert verify_signature(keccak(message), tx["signature"], tx["from"])

    # And the signature is a real secp256k1 one: recovering it from the
    # same digest must yield the wallet's address, not an Ed25519 key's.
    sig_bytes = bytes.fromhex(tx["signature"])
    assert len(sig_bytes) == 65
    recovered = eth_keys_keys.Signature(sig_bytes).recover_public_key_from_msg_hash(keccak(message))
    assert recovered.to_checksum_address() == ACCOUNT
