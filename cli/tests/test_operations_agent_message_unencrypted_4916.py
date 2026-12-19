"""PLAYER-G3-AGENT-MSG-UNSUPPORTED-CIPHER-1 (#4916):
``aitbc operations agent message --wallet <name>`` must load an
*unencrypted* file wallet instead of failing with
``Unsupported cipher in keystore``.

Game 3 S64: ``user2`` is an unencrypted sandbox wallet that every other
command signs with fine. ``message`` called
``utils.wallet.decrypt_private_key`` unconditionally — a helper that only
understands encrypted keystore formats (v1.0 private_key dict,
aes-256-gcm, fernet) — so a plain-string ``private_key`` fell through to
the cipher check. The command now reads the wallet JSON first and only
decrypts when the file is actually encrypted, the same shape
``transactions send`` uses.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

ACCOUNT = "0x6dB6EBAda5ab0d00041FDCa3a409EE0aA15B5F2f"
PROVIDER = "0x17B9ED0c7b8b0d0B30Fa3d4BbE2F6a0Abb679d"
# 32-byte key — ed25519.FromPrivateBytes accepts any 32 bytes, so the
# command reaches the signing/submit path deterministically.
KEY_HEX = "ab" * 32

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
    """Drive `operations agent message` against a file wallet + mock RPC."""
    (tmp_path / "user2.json").write_text(json.dumps(wallet_data))
    client = MagicMock()
    client.get.return_value = {"nonce": 7}
    client.post.return_value = {"transaction_hash": "0xtx"}
    env = {"AITBC_WALLET_DIR": str(tmp_path), "CHAIN_ID": "ait-test-1"}
    if extra_env:
        env.update(extra_env)
    from aitbc_cli.commands.operations import operations

    with (
        patch.dict("os.environ", env),
        patch("aitbc_cli.commands.operations.AITBCHTTPClient", return_value=client),
        # The pre-fix code path called this unconditionally; leaving it
        # unpatched means a regression to it fails loudly on the real
        # "Unsupported cipher" error instead of being masked.
    ):
        result = runner.invoke(operations, MESSAGE_ARGS, obj={"output_format": "table"})
    return result, client


def _all_output(result) -> str:
    return f"{result.output}{getattr(result, 'stderr', '') or ''}"


@pytest.mark.unit
def test_unencrypted_wallet_signs_and_sends(runner, tmp_path):
    """The player's repro: plain-string private_key, no encrypted flag —
    the command must sign and submit, not die on 'Unsupported cipher'."""
    result, client = _invoke(runner, tmp_path, {"address": ACCOUNT, "private_key": KEY_HEX})

    out = _all_output(result)
    assert result.exit_code == 0, out
    assert "Unsupported cipher" not in out
    assert "Message sent successfully" in out
    sent = client.post.call_args.kwargs["json"]
    assert sent["from"] == ACCOUNT
    assert sent["signature"]
    assert sent["public_key"]


@pytest.mark.unit
def test_unencrypted_wallet_with_0x_prefix_signs(runner, tmp_path):
    """0x-prefixed plaintext keys are stripped before fromhex — same
    tolerance `transactions send` has."""
    result, client = _invoke(runner, tmp_path, {"address": ACCOUNT, "private_key": "0x" + KEY_HEX})

    out = _all_output(result)
    assert result.exit_code == 0, out
    assert "Unsupported cipher" not in out
    assert client.post.called


@pytest.mark.unit
def test_encrypted_wallet_still_decrypts(runner, tmp_path):
    """Control: an encrypted wallet (private_key dict + encrypted flag)
    still routes through decrypt_private_key — the unencrypted shortcut
    must not swallow the encrypted path."""
    wallet = {"address": ACCOUNT, "encrypted": True, "private_key": {"encrypted_data": "x"}}
    (tmp_path / "user2.json").write_text(json.dumps(wallet))
    client = MagicMock()
    client.get.return_value = {"nonce": 7}
    client.post.return_value = {"transaction_hash": "0xtx"}
    decrypt = MagicMock(return_value=KEY_HEX)
    from aitbc_cli.commands.operations import operations

    with (
        patch.dict(
            "os.environ",
            {"AITBC_WALLET_DIR": str(tmp_path), "CHAIN_ID": "ait-test-1", "AITBC_WALLET_PASSWORD": "pw"},
        ),
        patch("aitbc_cli.commands.operations.AITBCHTTPClient", return_value=client),
        patch("aitbc_cli.commands.operations.decrypt_private_key", decrypt),
    ):
        result = runner.invoke(operations, MESSAGE_ARGS, obj={"output_format": "table"})

    out = _all_output(result)
    assert result.exit_code == 0, out
    decrypt.assert_called_once()
    assert client.post.called
