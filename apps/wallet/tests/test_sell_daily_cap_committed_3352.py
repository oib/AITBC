"""Pins for AUDIT-WALLET-SELL-DAILY-CAP-ACCOUNTING-DRIFT-1 (#3352).

The 24h committed-ETH sums (``get_sell_eth_committed_since`` /
``get_exchange_eth_committed_since`` — the daily-cap basis and the
/v1/bridge/float window) drifted both ways:

- a 'reorged' row whose ETH release already left dropped out of the sum
  (status vocabulary, not outcome), under-counting the cap;
- refund rows that passed 'releasing' stayed counted while parked in
  'needs_review_sweep' (and 'reorged' after a refund-lane sweep),
  over-counting it;
- every 'releasing'/'released' status write re-stamped ``released_at``,
  so a re-driven lane restarted the 24h window.

The fix counts rows by whether an ETH release LEFT — ``eth_tx_hash``
present (recorded with the 'releasing' intent) and not proven absent
(refund-spine statuses, or a definitively-refund sweep blob on the
lane-ambiguous statuses) — and makes the lifecycle timestamp
first-write-wins.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge.bridge_db import (
    get_exchange_eth_committed_since,
    get_exchange_settlement,
    get_sell_eth_committed_since,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_settlement,
    insert_sell_lock,
    update_exchange_settlement,
    update_sell_lock_status,
)

SHOP_AIT = "0x" + "44" * 20
SELLER_AIT = "0x" + "55" * 20
BUYER_AIT = "0x" + "66" * 20
SHOP_ETH = "0x" + "77" * 20


def _since_24h() -> str:
    return (datetime.now(UTC) - timedelta(hours=24)).isoformat()


def _sell_blob(reason: str | None, to: str) -> str:
    payload: dict = {"sell_ref": "0x" + "aa" * 32}
    if reason is not None:
        payload["reason"] = reason
    return json.dumps({"to": to, "nonce": 3, "payload": payload})


@pytest.fixture
def ledger(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield db_path


def _released_sell_lock(ait_tx_hash: str, eth_amount: Decimal = Decimal("0.02")) -> None:
    """A lock that recorded a release intent: 'releasing' stamps
    released_at and persists eth_tx_hash in one write."""
    insert_sell_lock(
        ait_tx_hash=ait_tx_hash,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=eth_amount,
        status="locked",
        locked_height=900,
    )
    assert update_sell_lock_status(
        ait_tx_hash, "releasing", eth_tx_hash="0x" + "ee" * 32, release_nonce=7, expected_statuses={"locked"}
    )


def _settlement_with_release(ref_id: int, eth_amount: Decimal = Decimal("0.02")) -> str:
    sid = insert_exchange_settlement(
        "trade",
        ref_id,
        buyer_address=BUYER_AIT,
        seller_address=SELLER_AIT,
        seller_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        eth_amount=eth_amount,
        fee_ait=Decimal("0.05"),
    )
    assert sid is not None
    assert update_exchange_settlement(sid, "releasing", eth_tx_hash="0x" + "ee" * 32, release_nonce=7)
    return sid


class TestSellCommittedCountsWhatLeft:
    def test_released_row_counts(self, ledger):
        h = "0x" + "a1" * 32
        _released_sell_lock(h)
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_reorged_row_with_sent_eth_still_counts(self, ledger):
        """The drift: ETH left, then the inbound AIT lock reorged out and
        the sweep's canonical check parked the row 'reorged'. The old
        status list dropped it — the cap must still see the spend."""
        h = "0x" + "a2" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "reorged", expected_statuses={"releasing"})
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_refund_spine_row_with_hash_does_not_count(self, ledger):
        """Release proven not_sent -> refund_pending: the hash stays on the
        row but the ETH provably never left."""
        h = "0x" + "a3" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "refund_pending", expected_statuses={"releasing"})
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0")

    def test_needs_review_sweep_refund_blob_does_not_count(self, ledger):
        """Parked refund-lane sweep: status alone can't tell the lane —
        the intent blob's refund reason proves no ETH left."""
        h = "0x" + "a4" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "released", expected_statuses={"releasing"})
        assert update_sell_lock_status(
            h,
            "needs_review_sweep",
            escrow_out_tx=_sell_blob("refund", SHOP_AIT),
            expected_statuses={"released"},
        )
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0")

    def test_needs_review_sweep_settle_blob_counts(self, ledger):
        h = "0x" + "a5" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "released", expected_statuses={"releasing"})
        assert update_sell_lock_status(
            h,
            "needs_review_sweep",
            escrow_out_tx=_sell_blob("sell_settle", "0x" + "88" * 20),
            expected_statuses={"released"},
        )
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_needs_review_sweep_ambiguous_blob_counts_conservatively(self, ledger):
        """No readable lane -> count: under-counting the cap is the unsafe
        direction."""
        h = "0x" + "a6" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "released", expected_statuses={"releasing"})
        assert update_sell_lock_status(h, "needs_review_sweep", escrow_out_tx="not-json", expected_statuses={"released"})
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_written_off_with_release_hash_counts(self, ledger):
        """ETH-13 preserved: operator write-off does not undo a payment."""
        h = "0x" + "a7" * 32
        _released_sell_lock(h)
        assert update_sell_lock_status(h, "written_off", expected_statuses={"releasing"})
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_row_without_release_hash_never_counts(self, ledger):
        """A lock parked pre-release has no eth_tx_hash — nothing left."""
        insert_sell_lock(
            ait_tx_hash="0x" + "a8" * 32,
            shop_ait_address=SHOP_AIT,
            shop_eth_address=SHOP_ETH,
            amount_ait=Decimal("10"),
            eth_amount=Decimal("0.02"),
            status="written_off",
            locked_height=900,
        )
        assert get_sell_eth_committed_since(_since_24h()) == Decimal("0")


class TestExchangeCommittedCountsWhatLeft:
    def test_settlement_released_counts(self, ledger):
        _settlement_with_release(501)
        assert get_exchange_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_needs_review_sweep_refund_blob_does_not_count(self, ledger):
        sid = _settlement_with_release(502)
        assert update_exchange_settlement(sid, "released")
        blob = json.dumps({"to": SELLER_AIT, "payload": {"reason": "refunding"}})
        assert update_exchange_settlement(sid, "needs_review_sweep", escrow_out_tx=blob)
        assert get_exchange_eth_committed_since(_since_24h()) == Decimal("0")

    def test_needs_review_sweep_settle_blob_counts(self, ledger):
        sid = _settlement_with_release(503)
        assert update_exchange_settlement(sid, "released")
        blob = json.dumps({"to": BUYER_AIT, "payload": {"reason": "settling"}})
        assert update_exchange_settlement(sid, "needs_review_sweep", escrow_out_tx=blob)
        assert get_exchange_eth_committed_since(_since_24h()) == Decimal("0.02")

    def test_refund_pending_with_hash_does_not_count(self, ledger):
        sid = _settlement_with_release(504)
        assert update_exchange_settlement(sid, "refund_pending")
        assert get_exchange_eth_committed_since(_since_24h()) == Decimal("0")


class TestReleasedAtFirstWriteWins:
    def test_released_write_does_not_move_the_intent_stamp(self, ledger, tmp_path):
        h = "0x" + "b1" * 32
        _released_sell_lock(h)
        # Simulate the intent having happened yesterday: backdate the stamp,
        # then confirm the release — released_at must NOT advance.
        conn = sqlite3.connect(tmp_path / "bridge.db")
        conn.execute(
            "UPDATE bridge_sell_locks SET released_at = ? WHERE ait_tx_hash = ?",
            ("2020-01-01T00:00:00+00:00", h),
        )
        conn.commit()
        conn.close()

        assert update_sell_lock_status(h, "released", expected_statuses={"releasing"})
        # A same-status audit rewrite must not re-stamp either.
        assert update_sell_lock_status(h, "released", expected_statuses={"released"})

        row = get_sell_lock_by_ait_tx_hash(h)
        assert row["released_at"] == "2020-01-01T00:00:00+00:00"
        # The window keys off the unmoved intent stamp: a 2019 cutoff sees
        # the spend, a 2021 cutoff does not — the 'released' rewrite did
        # not drag the row into a fresh 24h window.
        assert get_sell_eth_committed_since("2019-01-01T00:00:00+00:00") == Decimal("0.02")
        assert get_sell_eth_committed_since("2021-01-01T00:00:00+00:00") == Decimal("0")

    def test_settlement_released_at_first_write_wins(self, ledger, tmp_path):
        sid = _settlement_with_release(601)
        conn = sqlite3.connect(tmp_path / "bridge.db")
        conn.execute(
            "UPDATE exchange_settlements SET released_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00+00:00", sid),
        )
        conn.commit()
        conn.close()

        assert update_exchange_settlement(sid, "released")
        assert update_exchange_settlement(sid, "released")
        row = get_exchange_settlement("trade", 601)
        assert row["released_at"] == "2020-01-01T00:00:00+00:00"
