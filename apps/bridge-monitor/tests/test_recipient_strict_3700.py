"""#3700 AUDIT-BM-NONHEX-RECIPIENT-RETRIED-NOT-FAILED-1 pins.

A 42-char "0x"+non-hex UTF-8 recipient used to pass the lenient
``canonical_address`` shape check, fail only at signing time, and burn
the whole PENDING_RETRY budget (~73 min) before FAILED. The decoded
recipient is now strict-validated: non-hex falls through to None and the
designed ``_fail_unparseable_deposit`` path fails it immediately.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor, _recipient_from_decoded_bytes  # noqa: E402
from bridge_monitor import storage  # noqa: E402
from bridge_monitor.storage import BridgeDepositStatus  # noqa: E402


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        return BridgeMonitor()


def _tx_data_for(text: str) -> str:
    """tx-input hex carrying `text` as UTF-8 — the website's encoding."""
    return "0x" + text.encode().hex()


class TestRecipientStrictHex:
    def test_nonhex_42char_text_is_rejected(self):
        payload = ("0x" + "z" * 40).encode()
        assert _recipient_from_decoded_bytes(payload) is None

    def test_valid_hex_recipient_accepted(self):
        addr = "0x" + "ab" * 20
        out = _recipient_from_decoded_bytes(addr.encode())
        assert out is not None and out.lower() == addr

    def test_raw_20byte_fallback_still_works(self):
        out = _recipient_from_decoded_bytes(bytes(range(20)))
        assert out == "0x" + bytes(range(20)).hex()

    def test_parse_ait_recipient_rejects_nonhex_tx_data(self, monitor):
        assert monitor.parse_ait_recipient(_tx_data_for("0x" + "z" * 40)) is None
        assert monitor.parse_ait_recipient(_tx_data_for("0x" + "ab" * 20)) is not None


class TestUnpayableRecipientFailsImmediately:
    def test_first_sight_nonhex_recipient_is_failed_not_retried(self, monitor):
        """The deposit must reach FAILED with the designed reason on first
        sight — no PENDING_RETRY, no retry budget spent."""
        tx_data = _tx_data_for("0x" + "z" * 40)
        monitor.process_deposit("0xbadrcpt", "0xfrom", Decimal("0.5"), tx_data)

        row = storage.get_deposit("0xbadrcpt")
        assert row is not None
        assert row["status"] == BridgeDepositStatus.FAILED.value
        assert row["error_message"] == "Invalid AIT recipient address"
        assert int(row["retry_count"] or 0) == 0
