"""#5030 item-5 pin — unknown chain statuses must NOT count as failed.

``_probe_payout_status`` and the nonce-slot check treated everything except
``confirmed``/``pending``/``success``/empty as failed on chain. The audit
demonstrated the trap end to end: a sealed payout whose status read
``"sealed"`` — a spelling the chain does not produce today but a later
version might — was abandoned and the deposit paid again at the next nonce
(control ``"confirmed"``: one payment). Only a KNOWN failure status
(``failed``/``rejected``) may count as dead; anything unrecognized means
the payout may still be live, and abandoning it is the double-pay.
"""

from __future__ import annotations

import json as _json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bridge_monitor.main import BridgeMonitor  # noqa: E402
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
        m = BridgeMonitor()
    m._payout_wallet_balance = lambda: 10**15
    return m


def _probe_with_status(monitor, status: str):
    """Drive _probe_payout_status with a chain row carrying ``status``."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"block_height": 300, "status": status}
    http = MagicMock()
    http.get.return_value = resp
    with patch.object(monitor, "_rpc_http", return_value=http):
        return monitor._probe_payout_status("0xpayout")


class TestProbeStatusWhitelist:
    def test_unknown_status_is_not_failed(self, monitor):
        """The audit's repro spelling: 'sealed' must not read as failed —
        pre-fix the blacklist counted it as a failure."""
        _, failed = _probe_with_status(monitor, "sealed")
        assert failed is False

    def test_other_unknown_spellings_not_failed(self, monitor):
        for status in ("reverted", "apply_error", "dropped", "expired"):
            _, failed = _probe_with_status(monitor, status)
            assert failed is False, status

    def test_known_failures_still_count(self, monitor):
        for status in ("failed", "rejected"):
            _, failed = _probe_with_status(monitor, status)
            assert failed is True, status

    def test_known_good_not_failed(self, monitor):
        for status in ("confirmed", "success", "pending", ""):
            _, failed = _probe_with_status(monitor, status)
            assert failed is False, status


def _submitted_row(monitor):
    from bridge_monitor.storage import create_deposit, update_deposit

    envelope = {
        "type": "TRANSFER",
        "nonce": 7,
        "from": "0x" + "b" * 40,
        "to": "0x" + "d" * 40,
        "amount": 1,
        "fee": 1,
        "payload": {"amount": 1},
        "signature": "0xab",
    }
    payout_hash = monitor._envelope_tx_hash(envelope)
    create_deposit("0xunk", "0xfrom", "1.0", "0x" + "d" * 40)
    update_deposit(
        "0xunk",
        ait_amount="1",
        signed_tx=_json.dumps(envelope),
        envelope_hash=payout_hash,
        ait_tx_hash=payout_hash,
        status=BridgeDepositStatus.SUBMITTED,
    )
    return envelope, payout_hash


def _ours_row(envelope, status):
    return {
        "tx_hash": "0x" + "9" * 64,
        "nonce": envelope["nonce"],
        "block_height": 300,
        "status": status,
        "type": envelope.get("type", "TRANSFER"),
        "sender": envelope.get("from"),
        "recipient": envelope.get("to"),
        "value": envelope.get("amount"),
        "fee": envelope.get("fee"),
        "payload": envelope.get("payload") or {},
    }


class TestSlotCheckWhitelist:
    def test_unknown_slot_status_refuses_abandon(self, monitor):
        """The audit's end-to-end trap: our envelope sealed at its nonce
        slot with status 'sealed' — pre-fix the slot check read it as
        dead-by-revert, freed the row, and the re-signed payout double-paid.
        Unknown must refuse: funds may have moved."""
        envelope, _ = _submitted_row(monitor)
        landed = _ours_row(envelope, "sealed")
        with (
            patch.object(monitor, "_account_nonce", return_value=9),
            patch.object(monitor, "_tx_on_chain", return_value=False),
            patch.object(monitor, "_payout_account_txs", return_value=[landed]),
        ):
            ok, msg = monitor.abandon_payout("0xunk")
        assert not ok, f"unknown slot status allowed the abandon: {msg}"
        from bridge_monitor.storage import get_deposit

        assert get_deposit("0xunk")["status"] == BridgeDepositStatus.SUBMITTED.value

    def test_rejected_slot_status_still_allows_abandon(self, monitor):
        """Control: the chain's real dead-letter spelling must keep the
        #2830 dead-by-revert path alive — a rejected apply moved no value."""
        envelope, _ = _submitted_row(monitor)
        landed = _ours_row(envelope, "rejected")
        with (
            patch.object(monitor, "_account_nonce", return_value=9),
            patch.object(monitor, "_tx_on_chain", return_value=False),
            patch.object(monitor, "_payout_account_txs", return_value=[landed]),
        ):
            ok, msg = monitor.abandon_payout("0xunk")
        assert ok, msg

    def test_confirmed_slot_status_refuses(self, monitor):
        """Regression control: confirmed at the slot has always refused."""
        envelope, _ = _submitted_row(monitor)
        landed = _ours_row(envelope, "confirmed")
        with (
            patch.object(monitor, "_account_nonce", return_value=9),
            patch.object(monitor, "_tx_on_chain", return_value=False),
            patch.object(monitor, "_payout_account_txs", return_value=[landed]),
        ):
            ok, _ = monitor.abandon_payout("0xunk")
        assert not ok
