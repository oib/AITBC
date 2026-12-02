"""``aitbc wallet address`` is a public read — no password required (#3134).

The wallet file stores ``address`` (and ``public_key``) in plaintext even
when ``private_key`` is encrypted, so displaying the address must not
demand the decryption password. The dev-portal quickstart's golden path
(``wallet create --password-stdin`` then ``wallet address``) failed in a
fresh non-TTY environment with "No wallet password available and no TTY"
because the command decrypted the key just to print a public field.

The ``--password*`` options remain accepted for script compatibility.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.wallet.basic import address

pytest.importorskip("yaml", reason="cli output helpers import yaml")

ADDRESS = "0x40c7181b639A2642294A802b1CD60C7a0d531a07"
WALLET_NAME = "dev-buyer-3134-pin"


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def enc_wallet(tmp_path, monkeypatch):
    """An encrypted wallet file (fake blob, real shape) plus a clean env."""
    for var in ("AITBC_WALLET_PASSWORD", "AITBC_WALLET_PASSWORD_FILE", f"AITBC_WALLET_PASSWORD_{WALLET_NAME}"):
        monkeypatch.delenv(var, raising=False)
    path = tmp_path / f"{WALLET_NAME}.json"
    path.write_text(
        json.dumps(
            {
                "wallet_id": WALLET_NAME,
                "type": "simple",
                "address": ADDRESS,
                "public_key": "04" + "ab" * 64,
                "private_key": {
                    "encrypted_data": "Z0FBQUFBQm9mUQ==",
                    "salt": "c2FsdHNhbHQ=",
                    "algorithm": "PBKDF2+Fernet",
                    "iterations": 390000,
                    "version": 1,
                },
                "encrypted": True,
                "created_at": "2026-12-02T00:00:00Z",
            }
        )
    )
    return tmp_path


def _obj(wallet_dir):
    return {"wallet_name": WALLET_NAME, "wallet_dir": wallet_dir, "output_format": "json"}


def test_address_prints_without_password_on_encrypted_wallet(runner, enc_wallet):
    """Fresh non-TTY env, encrypted wallet, no password source: rc=0."""
    result = runner.invoke(address, ["--name", WALLET_NAME], obj=_obj(enc_wallet))
    assert result.exit_code == 0, result.output
    body = json.loads(result.output[result.output.index("{") :])
    assert body["address"].lower() == ADDRESS.lower()


def test_address_still_accepts_password_stdin(runner, enc_wallet):
    """Backward compat: scripts that pass --password-stdin keep working."""
    result = runner.invoke(
        address,
        ["--name", WALLET_NAME, "--password-stdin"],
        obj=_obj(enc_wallet),
        input="whatever\n",
    )
    assert result.exit_code == 0, result.output


def test_address_aborts_when_wallet_has_no_address(runner, tmp_path, monkeypatch):
    for var in ("AITBC_WALLET_PASSWORD", "AITBC_WALLET_PASSWORD_FILE"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / f"{WALLET_NAME}.json").write_text(json.dumps({"wallet_id": WALLET_NAME, "encrypted": True}))
    result = runner.invoke(address, ["--name", WALLET_NAME], obj=_obj(tmp_path))
    assert result.exit_code != 0
    assert "no address field" in result.output
