"""Pins for AUDIT-WALLET-SELL-QUOTE-REUSE-AFTER-TERMINAL-LOCK-1 (#3351).

A locked sell quote admitted a second lock from the same shop once its
first lock reached a terminal status — ``_SELL_BINDING_STATUSES`` excluded
settled/refunded/failed, so the "bound" lookup found no sibling and the
second lock was priced at the frozen quote rate inside the quote window.

The fix binds a quote to exactly one lock *forever*: ``get_sell_lock_bound_to_quote``
counts a sibling as bound when it was admitted (``eth_amount`` persisted by
the pricing path — terminal statuses still consume) or is still live in a
binding status. Siblings that never reached admission (orphaned, reorged
pre-pricing) carry neither marker and still do not consume the quote —
preserving stranger-lock and retry semantics.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from wallet_app.bridge import sell_escrow_monitor as sellmon
from wallet_app.bridge.bridge_db import (
    get_sell_lock_bound_to_quote,
    init_db,
    insert_sell_lock,
    insert_sell_quote,
)

SHOP_AIT = "0x" + "11" * 20
SHOP_ETH = "0x" + "22" * 20
PRICED_ETH = Decimal("0.001")


@pytest.fixture
def db(tmp_path: Path):
    db_path = tmp_path / "bridge.db"
    with patch("wallet_app.bridge.bridge_db.DB_PATH", str(db_path)):
        init_db()
        yield


def _quote() -> str:
    expires = (datetime.now(UTC) + timedelta(seconds=900)).isoformat()
    return insert_sell_quote(
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        ait_amount=Decimal("10"),
        rate_eth_usd=Decimal("3000"),
        ait_usd=Decimal("0.28"),
        fee_ait=Decimal("0.05"),
        eth_amount=Decimal("0.0009"),
        expires_at=expires,
    )


def _lock(quote_id: str, tag: str, *, status: str = "locked", priced: bool = False) -> str:
    return insert_sell_lock(
        ait_tx_hash="0x" + tag * 32,
        shop_ait_address=SHOP_AIT,
        shop_eth_address=SHOP_ETH,
        amount_ait=Decimal("10"),
        quote_id=quote_id,
        eth_amount=PRICED_ETH if priced else None,
        status=status,
    )


def _row(tag: str, created_at: str = "2026-01-01T00:00:00+00:00") -> dict:
    return {"ait_tx_hash": "0x" + tag * 32, "created_at": created_at}


# Sibling rows inserted by the fixture carry real utc_now() created_at — a
# synthetic second lock must sort AFTER them for the before_created_at
# earliest-wins check.
_LATER = "2999-01-01T00:00:00+00:00"


class TestBoundLookup:
    def test_priced_terminal_sibling_is_bound(self, db):
        """A settled lock that was priced still consumes the quote."""
        q = _quote()
        _lock(q, "aa", status="settled", priced=True)
        bound = get_sell_lock_bound_to_quote(q, sellmon._SELL_BINDING_STATUSES)
        assert bound is not None and bound["ait_tx_hash"] == "0x" + "aa" * 32

    def test_unpriced_terminal_sibling_is_not_bound(self, db):
        """An orphaned lock never reached admission — no eth_amount, no
        binding status — so it does not consume the quote."""
        q = _quote()
        _lock(q, "bb", status="orphaned", priced=False)
        assert get_sell_lock_bound_to_quote(q, sellmon._SELL_BINDING_STATUSES) is None

    def test_live_binding_status_counts_without_price(self, db):
        """In-flight admission (queued_reserve before pricing persists)
        still counts via the status leg of the predicate."""
        q = _quote()
        _lock(q, "cc", status="queued_reserve", priced=False)
        bound = get_sell_lock_bound_to_quote(q, sellmon._SELL_BINDING_STATUSES)
        assert bound is not None and bound["ait_tx_hash"] == "0x" + "cc" * 32

    def test_earliest_bound_wins(self, db):
        q = _quote()
        _lock(q, "dd", status="refunded", priced=True)
        _lock(q, "ee", status="locked", priced=True)
        bound = get_sell_lock_bound_to_quote(q, sellmon._SELL_BINDING_STATUSES)
        assert bound["ait_tx_hash"] == "0x" + "dd" * 32


class TestQuoteAdmitsLock:
    def test_locked_quote_rejects_second_lock_after_settle(self, db):
        """The reported hole: quote 'locked', first lock settled, second
        lock already ledgered 'locked' — under the old binding-statuses
        lookup the settled sibling was invisible, bound_lock resolved to
        the second lock itself, and it priced at the frozen rate."""
        q = _quote()
        _lock(q, "aa", status="settled", priced=True)
        _lock(q, "bb", status="locked", priced=False)
        quote = {"id": q, "status": "locked"}
        assert sellmon._quote_admits_lock(_row("bb"), quote) is False

    def test_locked_quote_still_readmits_bound_lock(self, db):
        """Re-entry for the bound lock itself (queued_reserve/stale_price
        re-drive) still works after its status moved on."""
        q = _quote()
        _lock(q, "aa", status="queued_reserve", priced=True)
        quote = {"id": q, "status": "locked"}
        assert sellmon._quote_admits_lock(_row("aa"), quote) is True

    def test_expired_quote_rejects_after_priced_sibling_terminal(self, db):
        """Same hole on the expired-quote lane: a priced-then-settled
        sibling consumes the quote even though it is no longer 'live'."""
        q = _quote()
        _lock(q, "aa", status="settled", priced=True)
        _lock(q, "bb", status="locked", priced=False)
        quote = {"id": q, "status": "expired"}
        # The second row is NEWER than the settled sibling.
        row = _row("bb", created_at=_LATER)
        assert sellmon._quote_admits_lock(row, quote) is False

    def test_orphaned_sibling_frees_the_quote(self, db):
        """A stranger/orphan lock must not brick the real shop's quote —
        the retry path stays open."""
        q = _quote()
        _lock(q, "aa", status="orphaned", priced=False)
        _lock(q, "bb", status="locked", priced=False)
        quote = {"id": q, "status": "quoted"}
        row = _row("bb", created_at=_LATER)
        assert sellmon._quote_admits_lock(row, quote) is True

    def test_reorged_prepricing_sibling_frees_the_quote(self, db):
        """A lock whose inbound tx reorged out before pricing never bound —
        the shop's re-lock on the same quote is admitted."""
        q = _quote()
        _lock(q, "aa", status="reorged", priced=False)
        _lock(q, "bb", status="locked", priced=False)
        quote = {"id": q, "status": "quoted"}
        row = _row("bb", created_at=_LATER)
        assert sellmon._quote_admits_lock(row, quote) is True

    def test_quoted_quote_admits_first_lock(self, db):
        q = _quote()
        quote = {"id": q, "status": "quoted"}
        assert sellmon._quote_admits_lock(_row("aa"), quote) is True
