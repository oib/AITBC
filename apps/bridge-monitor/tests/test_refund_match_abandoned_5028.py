"""#5028 AUDIT-BM-REFUND-MATCH-MISSES-ABANDONED-1.

The refund matcher missed refunds of deposits whose payout was tried and
abandoned, and matched the same deposit more than once:

1. ``signed_tx IS NULL`` never rows the abandon path produces — it clears
   the dead envelope to ``''``. A deposit failed after abandoned payouts
   is exactly the row an operator refunds, and that refund booked
   ``unidentified``, which the reconcile treats as untrusted.
2. Nothing subtracted what bridge_outbound already recorded as refunded
   for the deposit, so a second transfer to the same depositor re-matched
   the same deposit — a double refund looked like two proper refunds.

Done when: the first refund is matched in both rows of the audit's table
and a second full refund is unidentified.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from bridge_monitor.storage import (
    BridgeDepositStatus,
    create_deposit,
    init_db,
    match_outbound_refund,
    record_outbound,
    update_deposit,
)

FIVE_ETH_WEI = 5 * 10**18


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "bridge_deposits.db")
    monkeypatch.setattr("bridge_monitor.storage.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("bridge_monitor.storage.DB_PATH", db_path)
    init_db()
    return db_path


def _failed_deposit(tx_hash: str, *, with_cleared_envelope: bool) -> None:
    """A terminal unpaid deposit of 5 ETH from the same sender — the audit's
    two rows: one failed after abandoned payouts (envelope cleared to ''),
    one over the cap before ever signing (signed_tx NULL)."""
    create_deposit(tx_hash, "0xdepositor", "5", "0x" + "d" * 40)
    if with_cleared_envelope:
        update_deposit(tx_hash, signed_tx="{}", status=BridgeDepositStatus.SUBMITTED)
        # the abandon write: envelope fields cleared to empty string, row re-queued
        update_deposit(tx_hash, signed_tx="", envelope_hash="", ait_tx_hash="")
    update_deposit(tx_hash, status=BridgeDepositStatus.FAILED, error_message="test terminal")


def test_first_refund_matches_after_abandoned_envelope(db):
    """Audit row 1: deposit failed after abandoned payouts — first refund
    must match, not book unidentified."""
    _failed_deposit("0xdepabandoned", with_cleared_envelope=True)
    assert match_outbound_refund("0xdepositor", FIVE_ETH_WEI) is not None


def test_first_refund_matches_unsigned_row(db):
    """Audit row 2 (control): never-signed over-cap row — matched before
    and after."""
    _failed_deposit("0xdepunsigned", with_cleared_envelope=False)
    assert match_outbound_refund("0xdepositor", FIVE_ETH_WEI) is not None


def test_second_full_refund_is_unidentified(db):
    """Once the deposit's amount is fully refunded the same deposit must not
    match again — a second full refund books unidentified."""
    _failed_deposit("0xdepdouble", with_cleared_envelope=False)
    first = match_outbound_refund("0xdepositor", FIVE_ETH_WEI)
    assert first is not None
    # ledger the first refund as the scan would
    record_outbound("0xout1", "0xdepositor", FIVE_ETH_WEI, 100, "refund", matched_deposit_tx=first)
    # a second full send to the same depositor must NOT re-match
    assert match_outbound_refund("0xdepositor", FIVE_ETH_WEI) is None


def test_partial_refunds_match_until_covered(db):
    """Partial refunds keep matching against the remaining amount, then stop:
    2 + 2 of 5 match, a further 2 (over the remaining 1) does not."""
    _failed_deposit("0xdeppartial", with_cleared_envelope=False)
    two = 2 * 10**18
    m1 = match_outbound_refund("0xdepositor", two)
    assert m1 is not None
    record_outbound("0xp1", "0xdepositor", two, 100, "refund", matched_deposit_tx=m1)
    m2 = match_outbound_refund("0xdepositor", two)
    assert m2 is not None
    record_outbound("0xp2", "0xdepositor", two, 101, "refund", matched_deposit_tx=m2)
    # remaining is 1 ETH — a further 2 ETH send exceeds it
    assert match_outbound_refund("0xdepositor", two) is None
    # but a send within the remainder still matches
    assert match_outbound_refund("0xdepositor", 10**18) is not None


def test_unmatched_kinds_do_not_count(db):
    """Only refund-kind legs matched to the deposit subtract — an
    unidentified send to the same address does not consume the refund budget."""
    _failed_deposit("0xdepunrel", with_cleared_envelope=False)
    record_outbound("0xu1", "0xdepositor", FIVE_ETH_WEI, 100, "unidentified")
    assert match_outbound_refund("0xdepositor", FIVE_ETH_WEI) is not None
