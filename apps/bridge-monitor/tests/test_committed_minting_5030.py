"""#5030 item-2 pin — 'minting' rows count as committed under a shared account.

``sum_committed_ait(shared_mint_account=True)`` added 'pending' and
'verified' wallet-side mint rows but not 'minting' — the in-between state
#4407 added wallet-side where the mint TRANSFER is being signed right now.
A mint in progress was missing from the payout-cap committed sum exactly
while it is most exposed, so the cap could approve a payout the float
cannot cover. Pin: a 'minting' row must count iff the accounts are shared.
"""

from __future__ import annotations

import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bridge_monitor import storage  # noqa: E402
from bridge_monitor.storage import BridgeDepositStatus  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "deposits.db"))
    storage.init_db()
    return storage


def _seed_wallet_rows(db) -> None:
    """One row per wallet-side mint vocabulary status, plus a monitor
    pipeline row as control. amount_ait is written directly — create_deposit
    starts it at '0' (the oracle-priced value lands via update_deposit)."""
    for tx_hash in ("0xp", "0xv", "0xm", "0xsub"):
        db.create_deposit(tx_hash, "0xfrom", "1", "0xrecipient")
    db.update_deposit("0xsub", status=BridgeDepositStatus.SUBMITTED)
    # 'verified'/'minting' are wallet-side vocabulary outside the monitor's
    # enum — write them directly like the wallet does in the shared DB.
    import sqlite3

    with sqlite3.connect(db.DB_PATH) as conn:
        for tx_hash, status, amount in (
            ("0xp", "pending", "10"),
            ("0xv", "verified", "20"),
            ("0xm", "minting", "40"),
            ("0xsub", "submitted", "7"),
        ):
            conn.execute(
                "UPDATE eth_deposits SET status=?, amount_ait=? WHERE tx_hash=?",
                (status, amount, tx_hash),
            )
        conn.commit()


def test_minting_counts_when_accounts_shared(db) -> None:
    _seed_wallet_rows(db)
    # shared: pending 10 + verified 20 + minting 40 + pipeline submitted 7
    assert storage.sum_committed_ait(shared_mint_account=True) == Decimal("77")


def test_minting_not_counted_when_accounts_split(db) -> None:
    _seed_wallet_rows(db)
    # split: only the monitor pipeline row counts
    assert storage.sum_committed_ait(shared_mint_account=False) == Decimal("7")


def test_minting_only_row(db) -> None:
    """The audit's minimal repro: a lone in-flight mint must not vanish."""
    db.create_deposit("0xmint", "0xfrom", "1", "0xrecipient")
    import sqlite3

    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE eth_deposits SET status='minting', amount_ait='33' WHERE tx_hash='0xmint'")
        conn.commit()
    assert storage.sum_committed_ait(shared_mint_account=True) == Decimal("33")
