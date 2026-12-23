"""#3697 pins: ``_payout_account_txs`` must page past the 500-row cap.

Pre-fix the method fetched ONE 500-row ``/rpc/transactions`` page and
returned None whenever the page was full — once the payout account had
500 transactions the nonce-slot verdict stayed "unknown" forever and
both auto-abandon and ``abandon-and-resign`` refused every stuck payout.

The fix walks history with ``before_id`` until the fetched sealed rows
reach the envelope's nonce (minimum sealed nonce <= need_nonce), accepts
a full first page that already covers it, and still fails closed when
``need_nonce`` is None, the page budget is exhausted, or cursors are
missing.
"""

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.main import BridgeMonitor  # noqa: E402

PAYOUT = "0x" + "b" * 40


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_ETH_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("GENESIS_WALLET_ADDRESS", PAYOUT)
    monkeypatch.setenv("GENESIS_WALLET_PRIVATE_KEY", "0x" + "c" * 64)
    monkeypatch.setenv("BRIDGE_MIN_DEPOSIT_AIT", "1")
    with patch("bridge_monitor.main.EthereumRPCClient"), patch("bridge_monitor.main.get_price_oracle"):
        return BridgeMonitor()


def _tx(nonce, tx_id, *, sealed=True, **over):
    """A /rpc/transactions row — 'other' occupant shape (different
    recipient than the envelope, so it can never match as 'ours')."""
    row = {
        "transaction_id": tx_id,
        "tx_hash": f"0x{tx_id:064x}",
        "nonce": nonce,
        "block_height": 1000 + tx_id if sealed else None,
        "status": "confirmed",
        "type": "TRANSFER",
        "sender": PAYOUT,
        "recipient": "0x" + "e" * 40,
        "value": 999,
        "fee": 360000,
        "payload": {"amount": 999},
    }
    row.update(over)
    return row


def _envelope(nonce=50):
    return {
        "type": "TRANSFER",
        "nonce": nonce,
        "from": PAYOUT,
        "to": "0x" + "d" * 40,
        "amount": 1,
        "fee": 1,
        "payload": {"amount": 1},
    }


class _Resp:
    def __init__(self, rows):
        self.status_code = 200
        self._rows = rows

    def json(self):
        return self._rows


def _mock_pages(pages):
    """httpx.get stand-in serving ``pages`` in order; records params."""
    calls = []
    it = iter(pages)

    def fake_get(url, params=None, timeout=None):
        calls.append(dict(params or {}))
        try:
            return _Resp(next(it))
        except StopIteration:
            return _Resp([])

    return fake_get, calls


def test_full_first_page_covering_nonce_is_accepted(monitor):
    """500-row page whose sealed history already reaches nonce 50 → one
    fetch, verdict resolves instead of 'unknown'."""
    page = [_tx(50, 1000)] + [_tx(n, 1000 - n) for n in range(549, 50, -1)]
    assert len(page) == 500
    fake_get, calls = _mock_pages([page])
    with patch("httpx.Client.get", side_effect=fake_get):
        verdict, row = monitor._nonce_slot_verdict(_envelope(50))
    assert verdict == "other"
    assert row is not None and row["nonce"] == 50
    assert len(calls) == 1
    assert "before_id" not in calls[0]


def test_full_first_page_pages_back_with_before_id(monitor):
    """Page 1 full and not covering → second fetch carries before_id =
    lowest transaction_id of page 1; the slot row on page 2 resolves."""
    page1 = [_tx(600 - i, 4000 - i) for i in range(500)]  # nonces 600..101, ids 4000..3501
    slot = _tx(50, 3400)
    page2 = [slot, _tx(49, 3399)]
    fake_get, calls = _mock_pages([page1, page2])
    with patch("httpx.Client.get", side_effect=fake_get):
        verdict, row = monitor._nonce_slot_verdict(_envelope(50))
    assert verdict == "other"
    assert row["nonce"] == 50
    assert len(calls) == 2
    assert calls[1]["before_id"] == 3501  # min transaction_id of page 1


def test_short_page_returns_complete_history(monitor):
    rows = [_tx(50, 10), _tx(51, 11)]
    fake_get, calls = _mock_pages([rows])
    with patch("httpx.Client.get", side_effect=fake_get):
        got = monitor._payout_account_txs(need_nonce=50)
    assert got == rows
    assert len(calls) == 1


def test_full_page_without_need_nonce_pages_back_to_completion(monitor):
    """#5091 contract refinement: complete-history callers (the chain-dedup
    scan) no longer fail on a full first page — the walk pages back and a
    short closing page proves completeness. Fail-closed now means budget
    exhaustion or missing cursors, never a partial guess."""
    page1 = [_tx(600 - i, 4000 - i) for i in range(500)]
    page2 = [_tx(50, 3500)]  # short page closes the history
    fake_get, calls = _mock_pages([page1, page2])
    with patch("httpx.Client.get", side_effect=fake_get):
        rows = monitor._payout_account_txs()
    assert rows is not None and len(rows) == 501
    assert len(calls) == 2
    assert calls[1].get("before_id") == 3501


def test_complete_history_budget_exhaustion_still_fails_closed(monitor):
    """The safety invariant is unchanged: deeper than the page budget the
    complete-history caller gets None too — never a partial guess."""

    def fresh(i):
        return [_tx(5000, 90000 - i * 500 - j) for j in range(500)]

    pages = [fresh(i) for i in range(monitor._PAYOUT_TX_MAX_PAGES + 2)]
    fake_get, calls = _mock_pages(pages)
    with patch("httpx.Client.get", side_effect=fake_get):
        assert monitor._payout_account_txs() is None
    assert len(calls) == monitor._PAYOUT_TX_MAX_PAGES


def test_page_budget_exhaustion_fails_closed(monitor):
    """History deeper than _PAYOUT_TX_MAX_PAGES → None, never a guess."""

    # constant high nonce: sealed history never reaches need_nonce=1,
    # so every page stays full and the walk must hit the page budget.
    def fresh(i):
        return [_tx(5000, 90000 - i * 500 - j) for j in range(500)]

    pages = [fresh(i) for i in range(monitor._PAYOUT_TX_MAX_PAGES + 2)]
    fake_get, calls = _mock_pages(pages)
    with patch("httpx.Client.get", side_effect=fake_get):
        assert monitor._payout_account_txs(need_nonce=1) is None
    assert len(calls) == monitor._PAYOUT_TX_MAX_PAGES
