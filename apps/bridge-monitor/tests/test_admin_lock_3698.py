"""#3698 AUDIT-BM-ADMIN-LOCK-OPEN-RAISES-1 pins.

- ``try_admin_lock`` must treat an unopenable ``<ledger>.admin.lock``
  (e.g. a root:root 0600 file left by a root-run admin command) as
  "defer" — return None and emit a throttled CRITICAL naming the path
  and owner — never raise OSError through the payout paths.
- ``process_submitted_deposits`` must contain a failing
  ``_rebroadcast_if_stale`` per row so one poisoned deposit cannot skip
  the cycle's remaining checks.
"""

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor import storage  # noqa: E402
from bridge_monitor.main import BridgeMonitor  # noqa: E402
from bridge_monitor.storage import BridgeDepositStatus  # noqa: E402


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    """BridgeMonitor with temp DB and stubbed external deps (same shape
    as test_bridge_cas_1918)."""
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")

    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        return BridgeMonitor()


def _unopenable_lock(monkeypatch):
    """Make os.open raise PermissionError for *.admin.lock only — the
    shape a root:root 0600 lock file produces for the service uid."""
    real_open = os.open

    def fake_open(path, flags, *args, **kwargs):
        if str(path).endswith(".admin.lock"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fake_open)


class TestAdminLockUnopenable:
    def test_try_admin_lock_returns_none_and_alerts(self, monitor, monkeypatch, caplog):
        _unopenable_lock(monkeypatch)
        with caplog.at_level("CRITICAL"):
            fd = storage.try_admin_lock()
        assert fd is None
        crits = [r for r in caplog.records if r.levelname == "CRITICAL" and ".admin.lock" in r.getMessage()]
        assert crits, "unopenable lock must raise a throttled CRITICAL naming the path"
        assert "admin.lock" in crits[0].getMessage()

    def test_unopenable_lock_alert_is_throttled(self, monitor, monkeypatch, caplog):
        _unopenable_lock(monkeypatch)
        storage._admin_lock_alert_last.clear()
        with caplog.at_level("CRITICAL"):
            assert storage.try_admin_lock() is None
            assert storage.try_admin_lock() is None
        crits = [r for r in caplog.records if r.levelname == "CRITICAL"]
        assert len(crits) == 1, "the unopenable-lock alert must be throttled"

    def _submitted_row(self, monitor, tx_hash="0xunopen"):
        envelope = {
            "type": "TRANSFER",
            "chain_id": "ait-test",
            "from": "0x" + "b" * 40,
            "to": "0x" + "d" * 40,
            "amount": 123,
            "nonce": 7,
            "fee": 360000,
            "payload": {"amount": 123},
            "signature": "0xdeadbeef",
        }
        payout_hash = monitor._envelope_tx_hash(envelope)
        storage.create_deposit(tx_hash, "0xfrom", "1.0", "0x" + "d" * 40)
        storage.update_deposit(
            tx_hash,
            ait_amount="100",
            signed_tx=json.dumps(envelope),
            submitted_height=90,
            rebroadcast_count=0,
            ait_tx_hash=payout_hash,
            envelope_hash=payout_hash,
            status=BridgeDepositStatus.SUBMITTED,
        )
        return envelope

    def test_rebroadcast_defers_on_unopenable_lock(self, monitor, monkeypatch, caplog):
        """Real try_admin_lock (not mocked) with an unopenable lock file:
        the sweep defers — no POST, row stays SUBMITTED, budget untouched."""
        self._submitted_row(monitor)
        _unopenable_lock(monkeypatch)
        storage._admin_lock_alert_last.clear()
        with (
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_account_nonce", return_value=0),
            patch.object(monitor, "_post_signed_tx") as mock_post,
            patch("httpx.Client.get") as mock_get,
            caplog.at_level("CRITICAL"),
        ):
            mock_get.return_value = MagicMock(status_code=404)
            monitor.process_submitted_deposits()

        mock_post.assert_not_called()
        row = storage.get_deposit("0xunopen")
        assert row["status"] == BridgeDepositStatus.SUBMITTED.value
        assert row["rebroadcast_count"] == 0
        assert any(".admin.lock" in r.getMessage() for r in caplog.records if r.levelname == "CRITICAL")


class TestSubmittedSweepRowContainment:
    def _row(self, monitor, tx_hash):
        envelope = {
            "type": "TRANSFER",
            "chain_id": "ait-test",
            "from": "0x" + "b" * 40,
            "to": "0x" + "d" * 40,
            "amount": 123,
            "nonce": 7,
            "fee": 360000,
            "payload": {"amount": 123},
            "signature": "0xdeadbeef",
        }
        payout_hash = monitor._envelope_tx_hash(envelope)
        storage.create_deposit(tx_hash, "0xfrom", "1.0", "0x" + "d" * 40)
        storage.update_deposit(
            tx_hash,
            ait_amount="100",
            signed_tx=json.dumps(envelope),
            submitted_height=90,
            rebroadcast_count=0,
            ait_tx_hash=payout_hash,
            envelope_hash=payout_hash,
            status=BridgeDepositStatus.SUBMITTED,
        )
        return envelope

    def test_poisoned_rebroadcast_row_does_not_abort_sweep(self, monitor):
        """First row's _rebroadcast_if_stale raises; the second row must
        still be processed and nothing may propagate out of the sweep."""
        self._row(monitor, "0xpoison")
        env_good = self._row(monitor, "0xfine")

        real = monitor._rebroadcast_if_stale

        def flaky(d, head):
            if d["eth_tx_hash"] == "0xpoison":
                raise RuntimeError("simulated poisoned row")
            return real(d, head)

        with (
            patch.object(monitor, "_head_height", return_value=100),
            patch.object(monitor, "_account_nonce", return_value=0),
            patch.object(monitor, "_post_signed_tx", return_value="0xsame") as mock_post,
            patch.object(monitor, "_rebroadcast_if_stale", side_effect=flaky),
            patch("bridge_monitor.main.try_admin_lock", return_value=os.open(os.devnull, os.O_RDONLY)),
            patch("httpx.Client.get") as mock_get,
        ):
            mock_get.return_value = MagicMock(status_code=404)
            monitor.process_submitted_deposits()  # must not raise

        # The good row behind the poisoned one still got its rebroadcast.
        posted = [c.args[0] for c in mock_post.call_args_list]
        assert env_good in posted or len(posted) == 1
        row = storage.get_deposit("0xfine")
        assert row["rebroadcast_count"] == 1
