"""#5193 pins — three rare bond shapes must not give a wrong or never-ending
slash record. Follow-up to #5139.

1. Another slash used the bond up before ours applied: the bond record shows
   ``status == "slashed"`` with the SIBLING's hash. Pre-fix the blanket
   ``status == "slashed" → True`` books our row EXECUTED although our tx
   burned nothing — "a slash shown as carried out although it took nothing".
   The zeroing slash sealing BEFORE ours is decisive proof the bond was
   inactive at our apply: the row is moot.

2. Ours burned, a later slash overwrote the record, then the rest was
   released. A release can only apply to an ACTIVE bond, so a release sealing
   after ours proves the bond was active at our apply — we burned. Pre-fix
   the release zeroes the amount drop and overwrites the hash evidence: the
   row ends "moot" although the slash truly executed.

3. A bond the node answers 404 for must not be re-probed silently forever:
   after a horizon the row alerts at critical level instead of spinning.

The verdict logic under test is a pure function of the bond record plus the
seal-ordering positions of the row's own tx, the bond-recorded slash, and
the release tx.
"""

from __future__ import annotations


from coordinator_api.contexts.market.services.bond_slashing import BondSlashingService


def _row(pre_slash: int = 1000, amount: int = 400):
    class _R:
        id = "pend-5193"
        bond_id = "bond-1"
        job_id = "job-1"
        slash_amount_units = amount
        pre_slash_amount_units = pre_slash

    return _R()


def _chain(status: str, amount: int, slash_hash: str = "", released_hash: str = "") -> dict:
    return {
        "success": True,
        "bond_id": "bond-1",
        "amount": amount,
        "status": status,
        "slashed_tx_hash": slash_hash,
        "released_tx_hash": released_hash,
    }


# Positions are (block_height, transaction_id); higher means later.
OWN = (100, 500)
BEFORE = (99, 490)
AFTER = (101, 510)


def _verdict(chain, row, positions):
    return BondSlashingService._own_tx_burn_verdict(chain, row, "ownhash", positions)


def test_case1_sibling_zeroed_before_ours_is_moot_not_executed():
    """Attack pin 1 — the audit's case 1: bond used up by another slash that
    sealed BEFORE ours. The row must end moot, never executed."""
    chain = _chain("slashed", 0, slash_hash="siblinghash")
    positions = {"ownhash": OWN, "siblinghash": BEFORE}
    verdict = _verdict(chain, _row(), positions)
    assert verdict == "moot", f"a slash that burned nothing was recorded as: {verdict}"


def test_case1_zeroing_after_ours_means_we_burned():
    """Companion: the zeroing slash sealing AFTER ours proves the bond was
    still active when ours applied — ours burned."""
    chain = _chain("slashed", 0, slash_hash="siblinghash")
    positions = {"ownhash": OWN, "siblinghash": AFTER}
    assert _verdict(chain, _row(), positions) == "landed"


def test_case2_overwritten_then_released_is_executed_not_moot():
    """Attack pin 2 — the audit's case 2: release after our seal. A release
    can only apply to an active bond, so the bond was active at our apply:
    the slash executed even though the record was overwritten and released."""
    chain = _chain("released", 0, slash_hash="siblinghash", released_hash="relhash")
    positions = {"ownhash": OWN, "siblinghash": AFTER, "relhash": AFTER}
    verdict = _verdict(chain, _row(), positions)
    assert verdict == "landed", f"a slash that truly burned was recorded as: {verdict}"


def test_case2_release_before_ours_is_moot():
    """Companion: a release sealing BEFORE ours means the bond was inactive
    at our apply — nothing could burn."""
    chain = _chain("released", 0, slash_hash="", released_hash="relhash")
    positions = {"ownhash": OWN, "relhash": BEFORE}
    assert _verdict(chain, _row(), positions) == "moot"


def test_own_hash_on_record_stays_executed_control():
    """Control 1 — the ordinary case: the bond record names our tx. The
    effect handler only writes the hash on a true burn."""
    chain = _chain("slashed", 0, slash_hash="ownhash")
    assert _verdict(chain, _row(), {"ownhash": OWN}) == "landed"


def test_active_positive_bond_means_we_burned():
    """A bond still active with a positive amount was never zeroed — it was
    active and positive at every earlier moment, including our apply."""
    chain = _chain("active", 600, slash_hash="siblinghash")
    assert _verdict(chain, _row(), {"ownhash": OWN, "siblinghash": AFTER}) == "landed"


def test_unreadable_positions_never_guess():
    """Control 2 — when the ordering of the decisive tx cannot be read, the
    verdict is inconclusive: 'cannot tell' must not guess in either direction."""
    chain = _chain("slashed", 0, slash_hash="siblinghash")
    positions = {"ownhash": OWN}  # sibling position missing
    assert _verdict(chain, _row(), positions) == "inconclusive"


def test_same_block_ordering_uses_transaction_id():
    """Two slashes in one block order by transaction id — the overwrite
    proof must not misread same-block ordering."""
    chain = _chain("slashed", 0, slash_hash="siblinghash")
    positions = {"ownhash": (100, 500), "siblinghash": (100, 501)}
    assert _verdict(chain, _row(), positions) == "landed"
    positions2 = {"ownhash": (100, 500), "siblinghash": (100, 499)}
    assert _verdict(chain, _row(), positions2) == "moot"
