"""#5265 — the payment check and the chain code must never drift apart again.

The done-when the auditor set: run the SAME bookings through the chain's own
apply path and through the payment check, and compare both end dates. The
#5037 tests stayed green while the chain moved underneath them because they
drove only the check's own copy of the rule — this test has no copy: the
chain side is the real ``StateTransition.apply_transaction_guarded`` on a
real ORM chain (the #5038 harness shape), the check side is the real scan
over a raw chain.db-shaped sqlite carrying the same payments, and the block
version stamps the check derives its regimes from are the same versions the
apply side is driven with.

Price arithmetic is pinned separately in test_ipfs_sub_price_5037.py; here
every payment overpays wildly so the check credits everything and the
comparison isolates the expiry arithmetic, which is the half that consensus
keeps moving.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, create_engine, select

from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block, IPFSSubscription
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_transition import StateTransition
from aitbc.crypto.crypto import derive_ethereum_address
from aitbc.crypto.signature_recovery import canonical_address
from coordinator_api.contexts.ipfs.services import island_ipfs_access as svc

CHAIN = "ipfs-parity-5265"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
ISLAND = "isl_52655265-5265-4a4a-8a8a-526552655265"
KEY_A = "0x" + "11" * 32
ADDR_A = derive_ethereum_address(KEY_A)
TREASURY = derive_ethereum_address("0x" + "77" * 32)
GIB = 1024**3
RATE = 360_000
ACTIVATION = 0  # every payment judged — the parity test is not about the legacy exemption


def _signed_subscription(nonce: int, duration: int, quota: int = GIB, tx_hash: str | None = None) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": TREASURY,
        "amount": 10**12,  # wild overpayment — the expiry arithmetic is what is compared
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota},
        "type": "IPFS_SUBSCRIPTION",
        "chain_id": CHAIN,
        "tx_hash": tx_hash or "0x" + f"{nonce:02x}" * 32,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _apply_bookings(tmp_path: Path, bookings: list[tuple[int, int, int]], version_for, name: str) -> int:
    """Drive the real chain apply path: bookings of (height, duration, quota),
    versions decided per block height by version_for. Returns the recorded expiry."""
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    chain_metadata.create_all(engine)
    max_height = max(h for h, _, _ in bookings)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**18, nonce=1))
        session.add(Account(chain_id=CHAIN, address=TREASURY, balance=0, nonce=0))
        for h in range(0, max_height):
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash="0x" + f"{h:064x}",
                    parent_hash="0x00",
                    proposer="genesis",
                    timestamp=T0 + timedelta(seconds=60 * h),
                    tx_count=0,
                    block_metadata=json.dumps({"state_transition_version": version_for(h)}),
                )
            )
        session.commit()
    st = StateTransition()
    for i, (height, duration, quota) in enumerate(bookings, start=1):
        tx = _signed_subscription(i, duration, quota, tx_hash="0x" + f"{i:02x}" * 32)
        with Session(engine) as session:
            data = dict(tx)
            data["value"] = data["amount"]
            ok, err = st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=version_for(height), block_height=height
            )
            session.commit()
        assert ok, f"booking at height {height} must apply: {err}"
    with Session(engine) as session:
        row = session.exec(
            select(IPFSSubscription).where(
                IPFSSubscription.chain_id == CHAIN,
                IPFSSubscription.island_id == ISLAND,
                IPFSSubscription.member_address == ADDR_A,
            )
        ).first()
        assert row is not None
        return int(row.expires_at_block)


def _check_bookings(tmp_path: Path, bookings: list[tuple[int, int, int]], version_for, name: str) -> int:
    """Drive the real payment check: the same bookings as raw chain.db rows,
    block rows carrying the same version stamps. Returns the covered expiry."""
    db_dir = tmp_path / "data" / CHAIN
    db_dir.mkdir(parents=True, exist_ok=True)
    db_dir / f"{name}.db"
    # the scan opens <data>/<chain_id>/chain.db exactly — one file per scenario
    real = db_dir / "chain.db"
    if real.exists():
        real.unlink()
    with sqlite3.connect(str(real)) as conn:
        conn.execute("CREATE TABLE block (chain_id TEXT, height INTEGER, block_metadata TEXT)")
        conn.execute(
            'CREATE TABLE "transaction" (id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id TEXT, tx_hash TEXT,'
            " block_height INTEGER, sender TEXT, recipient TEXT, payload TEXT, value INTEGER, type TEXT, status TEXT)"
        )
        max_height = max(h for h, _, _ in bookings)
        for h in range(0, max_height + 1):
            conn.execute(
                "INSERT INTO block (chain_id, height, block_metadata) VALUES (?, ?, ?)",
                (CHAIN, h, json.dumps({"state_transition_version": version_for(h)})),
            )
        for i, (height, duration, quota) in enumerate(bookings, start=1):
            payload = json.dumps({"island_id": ISLAND, "duration_blocks": duration, "quota_bytes": quota})
            conn.execute(
                'INSERT INTO "transaction" (chain_id, tx_hash, block_height, sender, recipient, payload, value, type, status)'
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    CHAIN,
                    "0x" + f"{i:02x}" * 32,
                    height,
                    canonical_address(ADDR_A),
                    TREASURY,
                    payload,
                    10**12,
                    "IPFS_SUBSCRIPTION",
                    "confirmed",
                ),
            )
        conn.commit()
    cfg = {"activation_block": ACTIVATION, "payee": TREASURY, "rate": RATE}
    covered = svc.get_payment_covered_expiry(CHAIN, ISLAND, ADDR_A, cfg)
    assert covered is not None, "scan must read the scratch db"
    return covered


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def _version_const(v: int):
    return lambda h: v


def _version_rungs(v44: int, v47: int):
    def vf(h: int) -> int:
        if h >= v47:
            return 47
        if h >= v44:
            return 46
        return 43

    return vf


class TestCheckMirrorsChain:
    """The drift-proof contract: identical bookings, identical versions, and
    the check's covered expiry equals the chain's recorded expiry exactly."""

    def _parity(self, tmp_path: Path, bookings, version_for, name: str) -> None:
        chain_expiry = _apply_bookings(tmp_path, bookings, version_for, name + "-chain.db")
        check_expiry = _check_bookings(tmp_path, bookings, version_for, name)
        assert check_expiry == chain_expiry, (
            f"check and chain disagree: check covers {check_expiry}, chain records {chain_expiry} — "
            "the payment check no longer mirrors the consensus renewal rule"
        )

    def test_v47_before_end_renewal_stacks(self, data_dir, tmp_path):
        # buy 100 at height 1, renew 100 at height 51 (mid-life)
        self._parity(tmp_path, [(1, 100, GIB), (51, 100, GIB)], _version_const(47), "v47mid")

    def test_v46_same_shape_pools_without_stacking(self, data_dir, tmp_path):
        self._parity(tmp_path, [(1, 100, GIB), (51, 100, GIB)], _version_const(46), "v46mid")

    def test_v43_deep_past_accumulate_era(self, data_dir, tmp_path):
        self._parity(tmp_path, [(1, 100, GIB), (51, 100, GIB)], _version_const(43), "v43mid")

    def test_v47_after_end_renewal(self, data_dir, tmp_path):
        # renewal sealed after the first booking already expired
        self._parity(tmp_path, [(1, 100, GIB), (150, 100, GIB)], _version_const(47), "v47after")

    def test_v46_after_end_renewal(self, data_dir, tmp_path):
        self._parity(tmp_path, [(1, 100, GIB), (150, 100, GIB)], _version_const(46), "v46after")

    def test_mixed_era_history(self, data_dir, tmp_path):
        """Payments spanning a rung boundary: bought in the v43 accumulate
        era, renewed at v46, renewed again at v47 — each payment must be
        replayed under the rule of its own block, or the mixed history drifts."""
        vf = _version_rungs(v44=30, v47=60)
        bookings = [(1, 100, GIB), (45, 100, GIB), (70, 100, GIB)]
        self._parity(tmp_path, bookings, vf, "mixed")

    def test_v47_three_stacking_renewals(self, data_dir, tmp_path):
        bookings = [(1, 100, GIB), (51, 100, GIB), (101, 100, GIB)]
        self._parity(tmp_path, bookings, _version_const(47), "v47three")
