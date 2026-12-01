"""#3323 pins — aitbc-bridge-monitor rejects non-hex 0x recipients at parse
time and validates the payout-address env at startup.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor, _recipient_from_decoded_bytes


def test_recipient_from_bytes_rejects_non_hex():
    assert _recipient_from_decoded_bytes(("0x" + "z" * 40).encode()) is None
    assert _recipient_from_decoded_bytes(("0x" + "g" * 40).encode()) is None


def test_recipient_from_bytes_accepts_valid_evm():
    addr = "0x" + "ab" * 20
    out = _recipient_from_decoded_bytes(addr.encode())
    assert out is not None and out.lower() == addr


def test_recipient_from_bytes_raw_20_fallback():
    raw = bytes.fromhex("22" * 20)
    assert _recipient_from_decoded_bytes(raw) == "0x" + "22" * 20


def test_recipient_from_bytes_non_address_text():
    assert _recipient_from_decoded_bytes(b"hello world") is None


def _monitor_env(monkeypatch, tmp_path, payout_addr: str):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", payout_addr)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")


def test_payout_address_junk_refused_at_startup(tmp_path, monkeypatch):
    _monitor_env(monkeypatch, tmp_path, "0x" + "z" * 40)
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        with pytest.raises(RuntimeError, match="not a valid EVM address"):
            BridgeMonitor()


def test_payout_address_valid_starts(tmp_path, monkeypatch):
    _monitor_env(monkeypatch, tmp_path, "0x" + "b" * 40)
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        m = BridgeMonitor()
    assert m.genesis_wallet_address == "0x" + "b" * 40
