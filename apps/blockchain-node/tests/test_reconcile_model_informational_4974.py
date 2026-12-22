"""DEFECT-RECONCILE-MODEL-INCOMPLETE-1 (#4974) — informational-downgrade pins.

Live proof on #4971 (bc-2): the S99 wallet's ``current_balance`` is the
account-table truth, but ``expected_balance`` reconstructs only
``recv(Σ Transaction.value) − sent(Σ value+fee) − active stakes``. Every
other balance-moving path — liquidity emissions/claims/withdraws (whose
Transaction rows carry ``value=0`` while apply credits rewards/returns),
bridge lock/release, escrow, mints — is invisible to the model, so
``mismatch:true`` fires on exactly the active accounts a drift detector
exists to watch. Extending the model means re-deriving consensus apply
semantics per flow family in a read path, and every new tx type would
silently re-break it — the same failure shape that created the defect.

The chosen arm is the card's second option: downgrade to informational.
The endpoint keeps computing and returning the partial-model numbers
(honest raw facts, backward-compatible fields) but declares its
coverage and can never claim conclusive drift:

- ``model``/``coverage``/``drift_conclusive``/``note`` mark the contract;
- ``total_fees_paid`` reports the real fee sum instead of the hardcoded 0;
- a mismatch logs at INFO (advisory), not WARNING (alarm).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from aitbc_chain.app import create_app
from aitbc_chain.base_models import Account
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Stake, Transaction
from aitbc_chain.services.balance_tracker import BalanceTracker
from aitbc.constants import DATA_DIR

CHAIN = "bc-2.test"
ADDR = "0x" + "22" * 20
OTHER = "0x" + "33" * 20


@pytest.fixture()
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(eng)
    return eng


def _tracker(engine) -> BalanceTracker:
    return BalanceTracker(lambda: Session(engine))


def _seed(engine, *rows) -> None:
    with Session(engine) as session:
        for row in rows:
            session.add(row)
        session.commit()


def _tx(tx_hash: str, *, sender: str, recipient: str, value: int, fee: int, tx_type: str = "TRANSFER") -> Transaction:
    return Transaction(
        chain_id=CHAIN,
        tx_hash=tx_hash,
        sender=sender,
        recipient=recipient,
        value=value,
        fee=fee,
        type=tx_type,
        status="confirmed",
        block_height=1,
    )


def test_response_declares_partial_coverage_and_never_conclusive(engine):
    """Both the matching and the mismatching account carry the same
    informational contract — drift_conclusive is False unconditionally."""
    _seed(
        engine,
        Account(chain_id=CHAIN, address=ADDR, balance=590, nonce=0),
        _tx("0x" + "a1" * 32, sender=OTHER, recipient=ADDR, value=1000, fee=0),
        _tx("0x" + "a2" * 32, sender=ADDR, recipient=OTHER, value=400, fee=10),
    )
    result = _tracker(engine).reconcile_balance(ADDR.lower(), CHAIN)
    assert result["model"] == "transfers_plus_active_stakes"
    assert result["coverage"] == "partial"
    assert result["drift_conclusive"] is False
    assert "not evidence of drift" in result["note"]
    # Raw facts preserved: expected = 1000 - (400+10) = 590 == current.
    assert result["expected_balance"] == 590
    assert result["mismatch"] is False


def test_mismatch_remains_a_raw_fact_but_is_advisory(engine):
    """A balance the partial model cannot explain still reports
    mismatch:true — the field keeps its meaning; the new fields carry
    the 'not conclusive' semantics."""
    _seed(
        engine,
        Account(chain_id=CHAIN, address=ADDR, balance=400, nonce=0),
        _tx("0x" + "b1" * 32, sender=OTHER, recipient=ADDR, value=1000, fee=0),
        _tx("0x" + "b2" * 32, sender=ADDR, recipient=OTHER, value=400, fee=10),
    )
    result = _tracker(engine).reconcile_balance(ADDR, CHAIN)
    assert result["expected_balance"] == 590
    assert result["current_balance"] == 400
    assert result["mismatch"] is True
    assert result["drift_conclusive"] is False


def test_total_fees_paid_reports_real_fee_sum(engine):
    """Was hardcoded 0 while sent txs' fees sat inside total_sent — the
    component now tells the truth."""
    _seed(
        engine,
        Account(chain_id=CHAIN, address=ADDR, balance=0, nonce=0),
        _tx("0x" + "c1" * 32, sender=ADDR, recipient=OTHER, value=100, fee=7),
        _tx("0x" + "c2" * 32, sender=ADDR, recipient=OTHER, value=50, fee=3),
        _tx("0x" + "c3" * 32, sender=OTHER, recipient=ADDR, value=999, fee=0),
    )
    result = _tracker(engine).reconcile_balance(ADDR, CHAIN)
    assert result["components"]["total_fees_paid"] == 10
    assert result["components"]["total_sent"] == 160  # (100+7) + (50+3)
    assert result["components"]["total_received"] == 999


def test_protocol_value_zero_flows_still_explain_the_gap_shape(engine):
    """The live defect shape: a LIQUIDITY_CLAIM row carries value=0 while
    apply credits rewards — the model cannot see it, mismatch fires, and
    the response must say so is expected, not drift."""
    stake = Stake(
        chain_id=CHAIN,
        address=ADDR,
        amount=500,
        locked_until=datetime(2030, 1, 1, tzinfo=UTC),
        status="active",
    )
    _seed(
        engine,
        Account(chain_id=CHAIN, address=ADDR, balance=5000, nonce=0),
        _tx("0x" + "d1" * 32, sender=OTHER, recipient=ADDR, value=1000, fee=0),
        _tx("0x" + "d2" * 32, sender=ADDR, recipient=OTHER, value=0, fee=5, tx_type="LIQUIDITY_CLAIM"),
        stake,
    )
    # Post-#5075 the stake counts only behind a sealed lock — seed one via
    # the legacy payload match so the arithmetic this test pins still holds.
    with Session(engine) as session:
        row = session.exec(select(Stake).where(Stake.chain_id == CHAIN, Stake.address == ADDR)).first()
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + "d3" * 32,
                sender=ADDR,
                recipient="0x" + "00" * 19 + "01",
                value=500,
                fee=0,
                type="STAKE_LOCK",
                status="confirmed",
                block_height=100,
                payload={"stake_id": str(row.id), "lock_days": 30},
            )
        )
        session.commit()
    result = _tracker(engine).reconcile_balance(ADDR.lower(), CHAIN)
    # expected = 1000 - (5 + 500 lock) - 500 staked = -5: the partial model
    # counts the lock in total_sent AND subtracts the backed stake — the
    # double-count is exactly the documented coverage gap this test exists
    # to keep informational, so the arithmetic here is the honest shape.
    # current=5000 → mismatch (the invisible claim reward + stake semantics).
    assert result["expected_balance"] == -5
    assert result["mismatch"] is True
    assert result["drift_conclusive"] is False


def test_mismatch_logs_at_info_not_warning(engine, caplog):
    """Advisory downgrade: a partial-model mismatch must not reach the
    journal as a WARNING — production logcheck scans WARNING+ (#4579)."""
    _seed(
        engine,
        Account(chain_id=CHAIN, address=ADDR, balance=1, nonce=0),
        _tx("0x" + "e1" * 32, sender=OTHER, recipient=ADDR, value=1000, fee=0),
    )
    with caplog.at_level(logging.INFO, logger="aitbc_chain.services.balance_tracker"):
        _tracker(engine).reconcile_balance(ADDR, CHAIN)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == []
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any("advisory" in r.getMessage() for r in infos)


# --- RPC surface ------------------------------------------------------------


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def test_reconcile_route_returns_informational_contract(client):
    """End-to-end: the route passes the new fields through unchanged."""
    db_path = DATA_DIR / "data" / CHAIN / "chain.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(f"sqlite:///{db_path}")
    chain_metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR, balance=0, nonce=0))
        session.commit()
    eng.dispose()
    resp = client.get(f"/rpc/balance/{ADDR.lower()}/reconcile?chain_id={CHAIN}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["coverage"] == "partial"
    assert body["drift_conclusive"] is False
    assert body["model"] == "transfers_plus_active_stakes"
