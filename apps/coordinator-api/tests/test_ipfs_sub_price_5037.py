"""#5037 pins — the swarm key is served only while the subscription is PAID.

The paid island swarm key had no price and no payee on chain or at the
access check: the smallest amount the chain can express bought 10M blocks
of 1 PiB, paid to oneself. Operator decisions (23 Dec): price and payee are
set on the hub; payment is checked before the key is handed out; existing
subscriptions run until they expire; chain rules unchanged; an island
without a price stays open. Rate 0.01 AIT per GiB per 1000 blocks
(360_000 compute-units), payee the treasury, price by duration AND storage,
bill at least one full GiB rounded up, and on renewal bill the already
booked storage for the added time too.

The pin matrix is the auditor's done-when table plus his renewal cases.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from coordinator_api.contexts.ipfs.services import island_ipfs_access as svc
from aitbc.crypto.signature_recovery import canonical_address

CHAIN_ID = "testchain"
ISLAND = "island-a"
MEMBER = "0x" + "ab" * 20
TREASURY = "0x4aF8F36d91ff6b0125D18A76f242184e4F083EE0"
RATE = 360_000  # compute-units per GiB per 1000 blocks (0.01 AIT)
ACTIVATION = 500  # payments sealed below this height are legacy-exempt
GIB = 1024**3
CU_PER_AIT = 36_000_000


def _price(gib: int, blocks: int) -> int:
    """The exact integer price in compute-units at the operator rate."""
    return (RATE * gib * blocks + 999) // 1000


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(
        "ISLAND_IPFS_PRICE_CONFIG",
        json.dumps({ISLAND: {"cu_per_gib_per_1000_blocks": RATE, "payee": TREASURY, "activation_block": ACTIVATION}}),
    )
    return tmp_path


@pytest.fixture
def chain_db(data_dir: Path):
    """Scratch chain DB whose tables mirror the real schema shape. Tests
    drive rows through the returned builder."""
    db_dir = data_dir / CHAIN_ID
    db_dir.mkdir(parents=True)
    db = db_dir / "chain.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("CREATE TABLE block (chain_id TEXT, height INTEGER, block_metadata TEXT)")
        conn.execute(
            "CREATE TABLE ipfs_subscription (chain_id TEXT, island_id TEXT, member_address TEXT,"
            " expires_at_block INTEGER, quota_bytes INTEGER, used_bytes INTEGER)"
        )
        conn.execute(
            'CREATE TABLE "transaction" (id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id TEXT, tx_hash TEXT,'
            " block_height INTEGER, sender TEXT, recipient TEXT, payload TEXT, value INTEGER, type TEXT, status TEXT)"
        )
        conn.commit()
    return db


def _head(chain_db: Path, height: int) -> None:
    # The tip is a max() read, so inserting suffices — and the table must keep
    # its history: the #5265 v44-activation derivation reads version stamps
    # off historical rows, which a wipe-and-replace head would destroy.
    with sqlite3.connect(str(chain_db)) as conn:
        conn.execute("DELETE FROM block WHERE height = ?", (height,))
        conn.execute("INSERT INTO block (chain_id, height) VALUES (?, ?)", (CHAIN_ID, height))
        conn.commit()


def _subscription(chain_db: Path, expires: int, quota: int, used: int = 0, member: str = MEMBER) -> None:
    with sqlite3.connect(str(chain_db)) as conn:
        conn.execute("DELETE FROM ipfs_subscription")
        conn.execute(
            "INSERT INTO ipfs_subscription VALUES (?, ?, ?, ?, ?, ?)",
            (CHAIN_ID, ISLAND, canonical_address(member), expires, quota, used),
        )
        conn.commit()


def _payment(
    chain_db: Path,
    *,
    height: int,
    duration: int,
    quota: int,
    value: int,
    recipient: str = TREASURY,
    member: str = MEMBER,
    tx_hash: str | None = None,
) -> None:
    payload = json.dumps({"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota})
    with sqlite3.connect(str(chain_db)) as conn:
        conn.execute(
            'INSERT INTO "transaction" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status)'
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                CHAIN_ID,
                tx_hash or f"0x{height:064x}",
                height,
                canonical_address(member),
                recipient,
                payload,
                value,
                "IPFS_SUBSCRIPTION",
                "confirmed",
            ),
        )
        conn.commit()


def _active(chain_db: Path, head: int, expires: int, quota: int = GIB, member: str = MEMBER) -> bool:
    """The full serve-gate answer for a subscription row at a chain head."""
    _head(chain_db, head)
    _subscription(chain_db, expires, quota, member=member)
    return svc.is_ipfs_subscription_active(CHAIN_ID, ISLAND, member)


# --- the auditor's done-when matrix --------------------------------------


def test_control_right_amount_right_payee_serves(data_dir: Path, chain_db: Path) -> None:
    """CONTROL — 1 GiB for 1000 blocks at exactly 0.01 AIT to the treasury."""
    # payment sealed at height 600 (post-activation): expiry = 599 + 1000 = 1599
    _payment(chain_db, height=600, duration=1000, quota=GIB, value=_price(1, 1000))
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is True


def test_amount_too_small_no_key(data_dir: Path, chain_db: Path) -> None:
    _payment(chain_db, height=600, duration=1000, quota=GIB, value=_price(1, 1000) - 1)
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is False


def test_right_amount_to_wrong_payee_no_key(data_dir: Path, chain_db: Path) -> None:
    """Paying oneself the full price is still unpaid — the payee is the treasury."""
    _payment(chain_db, height=600, duration=1000, quota=GIB, value=_price(1, 1000), recipient=canonical_address(MEMBER))
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is False


def test_two_small_payments_do_not_add_up(data_dir: Path, chain_db: Path) -> None:
    """The minimum is per payment — two halves of the price buy nothing."""
    half = _price(1, 1000) // 2
    # each books 1 GiB for 1000 blocks (price 360000) but pays only half —
    # together they sum past the full price, yet neither one covers its own.
    _payment(chain_db, height=600, duration=1000, quota=GIB, value=half, tx_hash="0xa" + "0" * 63)
    _payment(chain_db, height=601, duration=1000, quota=GIB, value=half, tx_hash="0xb" + "0" * 63)
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is False


def test_legacy_subscription_runs_until_expiry(data_dir: Path, chain_db: Path) -> None:
    """Payment sealed before activation is price-exempt — even dust paid to oneself."""
    _payment(chain_db, height=100, duration=1500, quota=GIB, value=1, recipient=canonical_address(MEMBER))
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is True
    # ... but only until its expiry, not beyond.
    assert _active(chain_db, head=1600, expires=1599, quota=GIB) is False


def test_legacy_extended_underpaid_serves_only_until_old_expiry(data_dir: Path, chain_db: Path) -> None:
    """The matrix's most important case: a pre-change subscription extended
    after the change with a too-small payment keeps only its old expiry."""
    # legacy payment: 1 GiB until 1499 (sealed at 100, duration 1500 → expiry 99+1500)
    _payment(chain_db, height=100, duration=1500, quota=GIB, value=1, tx_hash="0xa" + "0" * 63)
    # post-activation extension: +2000 blocks for the same 1 GiB, but dust-paid.
    # chain row expiry becomes 1599+2000 — the extension itself is invalid.
    _payment(chain_db, height=1600, duration=2000, quota=GIB, value=1, tx_hash="0xb" + "0" * 63)
    # chain expiry reflects the extension the apply handler recorded.
    chain_expiry = 1599 + 2000
    assert _active(chain_db, head=1505, expires=chain_expiry, quota=GIB) is True  # before old expiry 1599: served
    assert _active(chain_db, head=1600, expires=chain_expiry, quota=GIB) is False  # past old expiry: NOT served


def test_island_without_price_stays_open(data_dir: Path, chain_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An island absent from the price config serves as today — with a log line."""
    monkeypatch.setenv(
        "ISLAND_IPFS_PRICE_CONFIG",
        json.dumps({"other-island": {"cu_per_gib_per_1000_blocks": RATE, "payee": TREASURY, "activation_block": ACTIVATION}}),
    )
    _payment(chain_db, height=600, duration=1000, quota=GIB, value=1, recipient=canonical_address(MEMBER))
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is True


# --- the price-by-duration-and-storage cases ------------------------------


def test_twice_duration_at_single_price_no_key(data_dir: Path, chain_db: Path) -> None:
    _payment(chain_db, height=600, duration=2000, quota=GIB, value=_price(1, 1000))
    assert _active(chain_db, head=1000, expires=2599, quota=GIB) is False


def test_twice_storage_at_single_price_no_key(data_dir: Path, chain_db: Path) -> None:
    _payment(chain_db, height=600, duration=1000, quota=2 * GIB, value=_price(1, 1000))
    assert _active(chain_db, head=1000, expires=1599, quota=2 * GIB) is False


def test_one_byte_bills_as_one_gib(data_dir: Path, chain_db: Path) -> None:
    """Rounding: 1 byte books as 1 GiB — paying the 1-GiB price serves."""
    _payment(chain_db, height=600, duration=1000, quota=1, value=_price(1, 1000))
    assert _active(chain_db, head=1000, expires=1599, quota=1) is True


def test_one_byte_paid_below_gib_price_no_key(data_dir: Path, chain_db: Path) -> None:
    """... and paying less than the rounded-up GiB price does not — a small
    booking never costs 0 but always costs the full GiB."""
    _payment(chain_db, height=600, duration=1000, quota=1, value=100)
    assert _active(chain_db, head=1000, expires=1599, quota=1) is False


def test_audit_price_examples(data_dir: Path, chain_db: Path) -> None:
    """The operator's example table verbatim, against the implementation's
    own pricing function: 10 GiB/100k blocks = 10 AIT,
    1 GiB/5,256,000 blocks = 52.56 AIT."""
    # red pre-fix: the attribute does not exist yet
    impl_price = svc.subscription_price_cu
    assert impl_price(10 * GIB, 100_000, RATE) == 10 * CU_PER_AIT
    assert impl_price(GIB, 5_256_000, RATE) == int(52.56 * CU_PER_AIT)
    assert impl_price(GIB, 1000, RATE) == int(0.01 * CU_PER_AIT)
    # zero-storage/zero-time bookings cost exactly 0 — the renewal arithmetic
    # must not invent a charge on an empty pool.
    assert impl_price(0, 1000, RATE) == 0
    assert impl_price(GIB, 0, RATE) == 0


# --- the renewal exploit cases --------------------------------------------


def test_large_short_renewed_small_long_paid_small_only(data_dir: Path, chain_db: Path) -> None:
    """The exploit: book 100 GiB for a short time properly paid, then renew
    with 1 GiB for a long time paying only the small part. The renewal must
    also bill the already-booked 100 GiB for the added time — so this payment
    is invalid and service ends at the FIRST expiry."""
    # first: 100 GiB, 1000 blocks, correctly paid, sealed at 600 → expiry 1599
    _payment(chain_db, height=600, duration=1000, quota=100 * GIB, value=_price(100, 1000), tx_hash="0xa" + "0" * 63)
    # renewal at height 1000: 1 GiB, 5000 blocks, paying only price(1 GiB, 5000).
    # apply semantics: expiry = max(1599, 999+5000)=5999, quota = 101 GiB.
    # correct renewal price would be price(1,5000-ish) + price(100, added=5999-1599).
    _payment(chain_db, height=1000, duration=5000, quota=GIB, value=_price(1, 5000), tx_hash="0xb" + "0" * 63)
    assert _active(chain_db, head=1500, expires=5999, quota=101 * GIB) is True  # before first expiry
    assert _active(chain_db, head=1600, expires=5999, quota=101 * GIB) is False  # past first expiry


def test_renewal_paying_the_full_renewal_price_serves(data_dir: Path, chain_db: Path) -> None:
    """CONTROL — the same renewal correctly paid: new storage for its booked
    time PLUS the already-booked storage for the added time."""
    _payment(chain_db, height=600, duration=1000, quota=100 * GIB, value=_price(100, 1000), tx_hash="0xa" + "0" * 63)
    # renewal at height 1000: purchase_height 999. new_expires = 999+5000 = 5999.
    # new storage 1 GiB booked for 5999-999 = 5000 blocks. added time = 5999-1599 = 4400.
    renewal_price = _price(1, 5000) + _price(100, 4400)
    _payment(chain_db, height=1000, duration=5000, quota=GIB, value=renewal_price, tx_hash="0xb" + "0" * 63)
    assert _active(chain_db, head=5900, expires=5999, quota=101 * GIB) is True


def _stamp(chain_db: Path, height: int, version: int) -> None:
    """A historical block row carrying a state-transition version stamp —
    the provenance the v44 activation derivation reads (#5265)."""
    with sqlite3.connect(str(chain_db)) as conn:
        conn.execute(
            "INSERT INTO block (chain_id, height, block_metadata) VALUES (?, ?, ?)",
            (CHAIN_ID, height, json.dumps({"state_transition_version": version})),
        )
        conn.commit()


# --- #5265: the payment check must mirror the v44 renewal rule ------------
#
# v44 (#5189) re-books quota on renewal instead of accumulating — the
# carried-quota extension charge only exists in the accumulate world.
# Demanding it past the v44 activation makes every renewal at the correct
# price book nothing: the row's exact complaint.


def test_post_v44_renewal_at_span_price_serves(data_dir: Path, chain_db: Path) -> None:
    """The audit case: once v44 is active, a renewal paying exactly the new
    booking's span — the honest renewal price — must book."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=700, duration=100, quota=GIB, value=_price(1, 100))
    _stamp(chain_db, 600, 44)  # v44 active from height 600
    # renewal purchase 699, expiry max(749, 799) = 799; head 750 is past the
    # initial 749 expiry, so only a correctly-judged renewal can serve.
    assert _active(chain_db, head=750, expires=799) is True


def test_post_v44_underpaid_span_renewal_still_books_nothing(data_dir: Path, chain_db: Path) -> None:
    """The tap stays shut: post-v44 a renewal paying less than the coverage it
    newly books is still invalid — the fix must not weaken the price judgment.
    The honest price of a same-quota renewal is the EXTENSION alone (coverage
    through the old expiry is already paid): here purchase 699 against expiry
    749, renewal to 799 — 50 blocks of extension, so extension-price-minus-one
    must book nothing even though it exceeds half the span price."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=700, duration=100, quota=GIB, value=_price(1, 50) - 1)
    _stamp(chain_db, 600, 44)
    assert _active(chain_db, head=750, expires=799) is False


def test_post_v44_overlap_upgrade_is_charged(data_dir: Path, chain_db: Path) -> None:
    """The exploit the extension-only rule would open: renewing with a LARGER
    quota re-books the overlap immediately — the upgrade over the covered
    remainder must be priced, or long-small-then-short-big is free storage."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    # at 700: 50 blocks of cover left. renewing 2 GiB for 100 blocks extends
    # to 799 — the honest price is the extension at the new quota PLUS the
    # overlap upgrade (the added GiB over the 50 covered blocks). Paying only
    # the extension at the new quota books nothing, so head 750 — past the
    # first booking's 749 — stays unserved.
    _payment(chain_db, height=700, duration=100, quota=2 * GIB, value=_price(2, 50))
    _stamp(chain_db, 600, 44)
    assert _active(chain_db, head=750, expires=799, quota=2 * GIB) is False


def test_post_v44_overlap_upgrade_paid_serves(data_dir: Path, chain_db: Path) -> None:
    """...and paying the full honest price — extension plus overlap upgrade —
    books, so the charge is a price and not a refusal."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    upgrade = _price(1, 50)  # the added GiB over the 50 covered blocks
    extension = _price(2, 50)  # the 50 new blocks at the re-booked 2 GiB
    _payment(chain_db, height=700, duration=100, quota=2 * GIB, value=upgrade + extension)
    _stamp(chain_db, 600, 44)
    assert _active(chain_db, head=750, expires=799, quota=2 * GIB) is True


def test_pre_v44_span_only_renewal_is_genuinely_underpaid(data_dir: Path, chain_db: Path) -> None:
    """The mirror runs both ways: WITHOUT v44 the chain really accumulates, so
    the same span-only payment IS an underpayment and must keep booking
    nothing — the check may not apply the new rule to the old world."""
    _payment(chain_db, height=550, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=580, duration=100, quota=GIB, value=_price(1, 100))
    # no v44 stamp anywhere — today's island-chain reality
    # renewal purchase 579, expiry max(649, 679) = 679, head 650 past 649.
    assert _active(chain_db, head=650, expires=679) is False


def test_pre_v44_full_price_renewal_still_serves(data_dir: Path, chain_db: Path) -> None:
    """And pre-v44 the accumulation-honest price — span plus the carried
    booking's extension — still books, exactly as before the fix."""
    _payment(chain_db, height=550, duration=100, quota=GIB, value=_price(1, 100))
    # purchase 579, expiry 679: span price 100 + carried 1 GiB for added 30
    span = _price(1, 100)
    carried = _price(1, 30)
    _payment(chain_db, height=580, duration=100, quota=GIB, value=span + carried)
    assert _active(chain_db, head=650, expires=679) is True


def test_mixed_history_post_v44_renewal_has_no_carried_charge(data_dir: Path, chain_db: Path) -> None:
    """A pre-v44 payment in the history must not resurrect the carried
    charge for a post-v44 renewal: replacement discards the accumulated
    booking, exactly as the apply handler does."""
    _payment(chain_db, height=550, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    _stamp(chain_db, 600, 44)
    # initial expiry 649; renewal purchase 649, expiry max(649, 749) = 749.
    # Under the accumulate rule the carried term here is a FULL second span —
    # the sharpest form of the overcharge.
    assert _active(chain_db, head=700, expires=749) is True


def test_v47_stacked_renewal_at_normal_price_serves(data_dir: Path, chain_db: Path) -> None:
    """The auditor's v47 table row: renewing BEFORE the end stacks the paid
    time — expiry extends from the old expiry by exactly the duration — so
    the extension IS the duration and the normal price must book exactly."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=700, duration=100, quota=GIB, value=_price(1, 100))
    _stamp(chain_db, 600, 44)
    _stamp(chain_db, 690, 47)
    # v47 renewal: expiry = max(749, 699) + 100 = 849 — under v46 arithmetic
    # it would be 799, so head 800 discriminates the regime the check uses.
    assert _active(chain_db, head=800, expires=849) is True


def test_pre_v47_same_bookings_do_not_stack(data_dir: Path, chain_db: Path) -> None:
    """The time arithmetic itself is version-gated: the identical payment
    history with v47 activating only AFTER the renewal pools by max instead —
    the check may not apply tonight's rule to yesterday's blocks."""
    _payment(chain_db, height=650, duration=100, quota=GIB, value=_price(1, 100))
    _payment(chain_db, height=700, duration=100, quota=GIB, value=_price(1, 100))
    _stamp(chain_db, 600, 44)
    _stamp(chain_db, 750, 47)  # v47 only after the renewal
    # v46 arithmetic: expiry max(749, 799) = 799 — head 800 must refuse.
    assert _active(chain_db, head=800, expires=849) is False


def test_scan_failure_fails_closed(data_dir: Path, chain_db: Path) -> None:
    """The module's #4394 doctrine extended: payment that cannot be read
    cannot be proven — no key, never a guess."""
    with sqlite3.connect(str(chain_db)) as conn:
        conn.execute('DROP TABLE "transaction"')
        conn.commit()
    assert _active(chain_db, head=1000, expires=1599, quota=GIB) is False


# --- #5288: the production probe sequence, exactly -------------------------
#
# The operator-ratified renewal probe on bc-2 (evidence #5265 comment
# 159227): a fresh booking sealed at 70695 with duration 150 booked expiry
# 70844; a same-quota renewal sealed at 70697 re-booked it to 70994 — the
# v47 stacking arithmetic exactly. The merge arithmetic the scan replayed
# before this row credits 70846 — 148 blocks short of chain truth. The fleet
# stamps: v44 from 69650, v47 from 70077.


def _probe_sequence(chain_db: Path, v47_at: int) -> None:
    _payment(chain_db, height=70695, duration=150, quota=GIB, value=_price(1, 150))
    _payment(chain_db, height=70697, duration=150, quota=GIB, value=_price(1, 150))
    _stamp(chain_db, 69650, 44)
    _stamp(chain_db, v47_at, 47)


def test_probe_sequence_covered_expiry_is_exactly_70994(data_dir: Path, chain_db: Path) -> None:
    """The probe heights verbatim: the covered expiry must reproduce the
    chain-booked 70994 — not the merge arithmetic's 70846. Every head in
    (70846, 70994] must serve: that range is exactly what the unmirrored
    scan denied a member who validly paid for it."""
    _probe_sequence(chain_db, v47_at=70077)
    # The expiry is exclusive (`head >= covered` refuses), so the last
    # serving head is 70993 — one block past the merge arithmetic's 70846
    # boundary the unmirrored scan enforced.
    assert _active(chain_db, head=70993, expires=70994) is True
    assert _active(chain_db, head=70846, expires=70994) is True
    assert _active(chain_db, head=70994, expires=70994) is False


def test_probe_sequence_pre_v47_era_would_merge_to_70846(data_dir: Path, chain_db: Path) -> None:
    """The era boundary on the same heights: when v47 activates only after
    the renewal, the identical sequence pools by max — expiry 70846 — and
    the stacked range must refuse. The mirror applies tonight's rule only
    to tonight's blocks."""
    _probe_sequence(chain_db, v47_at=70698)
    assert _active(chain_db, head=70845, expires=70846) is True
    assert _active(chain_db, head=70846, expires=70846) is False
