"""#3358: sell escrow key-slot hygiene.

The escrow slot used to accept a plaintext hex ``private_key``, never
checked the wallet JSON's mode/owner (only the credential file's), and
``poll_sells_once``/``_settlement_preflight`` ran ``_validate_escrow_key``
every cycle — a full decrypt that spawns ``systemd-creds decrypt`` on the
LXC path every 30 s. Now: plaintext is refused, the wallet file gets the
same 0600/root-or-service-owner check as the credential, and the per-poll
gate is stat-only (full validation stays at startup + inside signing).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aitbc.security.encryption import encrypt_value
from eth_keys import keys as eth_keys
from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge import exchange_settlement_monitor as esmon

TEST_KEY = "0x" + "22" * 32
PASSWORD = "test-escrow-pass"
ESCROW_ADDRESS = eth_keys.PrivateKey(bytes.fromhex("22" * 32)).public_key.to_checksum_address()


def _cfg(wallet_path: Path, cred_name: str = "sell-escrow-pass") -> Any:
    return SimpleNamespace(
        escrow_address=ESCROW_ADDRESS,
        escrow_wallet_path=str(wallet_path),
        escrow_credential_file="/nonexistent/cred",
        escrow_credential_name=cred_name,
        treasury_address="0x" + "33" * 20,
        chain_id="ait-testnet",
    )


def _sealed_wallet(tmp_path: Path, *, mode: int = 0o600, plaintext: bool = False) -> Path:
    wallet = tmp_path / "escrow.json"
    priv = TEST_KEY if plaintext else encrypt_value(TEST_KEY, PASSWORD)
    wallet.write_text(json.dumps({"address": ESCROW_ADDRESS, "private_key": priv}))
    wallet.chmod(mode)
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(exist_ok=True)
    (cred_dir / "sell-escrow-pass").write_text(PASSWORD + "\n")
    return wallet


@pytest.fixture
def cred_dir_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir(exist_ok=True)
    (cred_dir / "sell-escrow-pass").write_text(PASSWORD + "\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    monkeypatch.delenv("SELL_ESCROW_CREDENTIAL_FILE", raising=False)
    return cred_dir


def test_plaintext_private_key_refused(tmp_path: Path, cred_dir_env) -> None:
    wallet = _sealed_wallet(tmp_path, plaintext=True)
    with pytest.raises(ValueError, match="plaintext"):
        sellmon._load_escrow_key(_cfg(wallet))


def test_missing_private_key_refused(tmp_path: Path, cred_dir_env) -> None:
    wallet = tmp_path / "escrow.json"
    wallet.write_text(json.dumps({"address": ESCROW_ADDRESS}))
    wallet.chmod(0o600)
    with pytest.raises(ValueError, match="plaintext"):
        sellmon._load_escrow_key(_cfg(wallet))


def test_sealed_key_loads_and_derives(tmp_path: Path, cred_dir_env) -> None:
    wallet = _sealed_wallet(tmp_path)
    key = sellmon._load_escrow_key(_cfg(wallet))
    assert key.public_key.to_checksum_address() == ESCROW_ADDRESS


def test_wallet_file_mode_refused(tmp_path: Path, cred_dir_env) -> None:
    wallet = _sealed_wallet(tmp_path, mode=0o644)
    with pytest.raises(sellmon._CredentialMissing, match="mode not 0600"):
        sellmon._load_escrow_key(_cfg(wallet))


def test_wallet_file_missing_refused(tmp_path: Path, cred_dir_env) -> None:
    with pytest.raises(sellmon._CredentialMissing, match="missing or unreadable"):
        sellmon._load_escrow_key(_cfg(tmp_path / "absent.json"))


def test_relative_wallet_path_refused(tmp_path: Path, cred_dir_env, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(sellmon._CredentialMissing, match="not absolute"):
        sellmon._check_key_slot_file(Path("escrow.json"), "escrow wallet")


def test_per_poll_gate_is_stat_only() -> None:
    """Neither per-poll path may run the decrypting validator — the cheap
    stat-only slot check stands in for it; full validation is startup +
    signing."""
    sell_src = Path(sellmon.__file__).read_text()
    poll_body = sell_src.split("async def poll_sells_once", 1)[1].split("async def sell_monitor_loop", 1)[0]
    assert "_validate_escrow_key" not in poll_body
    assert "_check_key_slot_file" in poll_body

    preflight_src = Path(esmon.__file__).read_text()
    preflight = preflight_src.split("def _settlement_preflight", 1)[1].split("async def exchange_settlement_loop", 1)[0]
    assert "_validate_escrow_key" not in preflight
    assert "_check_key_slot_file" in preflight


def test_startup_and_signing_still_validate() -> None:
    """Startup probes and the signing path keep the full decrypting check."""
    sell_src = Path(sellmon.__file__).read_text()
    loop_body = sell_src.split("async def sell_monitor_loop", 1)[1]
    assert "_validate_escrow_key(cfg)" in loop_body

    from wallet_app.bridge import sell_escrow_settlement as sess

    sign_src = Path(sess.__file__).read_text()
    sign_body = sign_src.split("async def _sign_escrow_transfer", 1)[1].split("async def _update_lock_status_with_retry", 1)[0]
    assert "_load_escrow_key(cfg)" in sign_body
