"""SEMANTICS-BALANCE-LP-VISIBILITY-1 (#4976) — LP-position visibility pins.

Director ruling (comment 149030): the middle path — ``get_balance_breakdown``
gains a SEPARATE ``liquidity_staked`` component; LP positions are NOT folded
into ``staked`` (different instrument class: rewards, partial claims,
independent lock semantics). ``total_balance`` must include them or the
breakdown still overstates liquidity — the S99 wallet read
total=available while 1,440,000 units sat locked in 4 active
``liquidity_stake`` rows.

``reconcile_balance`` gets no model change (the #4974 advisory downgrade
already covers it): the ``note`` enumeration gains the LP-position class
explicitly so consumers know the expected model cannot see them.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from aitbc_chain.app import create_app
from aitbc_chain.base_models import Account, LiquidityStake
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.services.balance_tracker import BalanceTracker
from aitbc.constants import DATA_DIR

CHAIN = "bc-2.test"
# The live S99 evidence wallet shape: EIP-55 stored, queried lowercase.
CHECKSUMMED = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
LOWER = "0x08ab801150ef3496344cfa78fe025c3b48caf435"
OTHER = "0x" + "44" * 20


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


def _lp(stake_id: str, amount: int, *, status: str = "active", address: str = CHECKSUMMED) -> LiquidityStake:
    return LiquidityStake(
        stake_id=stake_id,
        chain_id=CHAIN,
        pool_id="main",
        address=address,
        amount=amount,
        status=status,
    )


def test_breakdown_reports_liquidity_staked_separately(engine):
    """The S99 shape: consensus stake + LP positions + a withdrawn LP row.
    liquidity_staked counts active positions only; staked stays pure."""
    _seed(
        engine,
        Account(chain_id=CHAIN, address=CHECKSUMMED, balance=489_485_454, nonce=0),
        _lp("liq_1", 400_000),
        _lp("liq_2", 400_000),
        _lp("liq_3", 400_000),
        _lp("liq_4", 240_000),
        _lp("liq_old", 999_999, status="withdrawn"),
    )
    breakdown = _tracker(engine).get_balance_breakdown(LOWER, CHAIN)
    assert breakdown["liquidity_staked"] == 1_440_000
    assert breakdown["staked"] == 0  # no consensus Stake rows — non-conflation
    assert breakdown["available_balance"] == 489_485_454
    assert breakdown["total_balance"] == 489_485_454 + 1_440_000


def test_liquidity_staked_is_case_insensitive(engine):
    """LP rows store EIP-55 via the EvmAddress column; the spellings match
    must still answer for lowercase and checksummed queries alike."""
    _seed(engine, _lp("liq_1", 123_456))
    for query in (LOWER, CHECKSUMMED, CHECKSUMMED.upper().replace("0X", "0x")):
        breakdown = _tracker(engine).get_balance_breakdown(query, CHAIN)
        assert breakdown["liquidity_staked"] == 123_456, query


def test_liquidity_staked_excludes_other_addresses_and_chains(engine):
    _seed(
        engine,
        _lp("liq_mine", 100),
        _lp("liq_theirs", 200, address=OTHER),
        LiquidityStake(
            stake_id="liq_otherchain",
            chain_id="other-chain",
            pool_id="main",
            address=CHECKSUMMED,
            amount=300,
            status="active",
        ),
    )
    breakdown = _tracker(engine).get_balance_breakdown(LOWER, CHAIN)
    assert breakdown["liquidity_staked"] == 100


def test_reconcile_note_enumerates_lp_positions(engine):
    """No model change — the advisory note names the invisible class so a
    consumer reading mismatch:true knows LP positions are outside it."""
    _seed(engine, Account(chain_id=CHAIN, address=CHECKSUMMED, balance=0, nonce=0))
    result = _tracker(engine).reconcile_balance(LOWER, CHAIN)
    assert "LiquidityStake" in result["note"]
    assert "liquidity_staked" in result["note"]
    assert result["drift_conclusive"] is False


# --- RPC surface ------------------------------------------------------------


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def test_balance_route_returns_liquidity_staked(client):
    db_path = DATA_DIR / "data" / CHAIN / "chain.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(f"sqlite:///{db_path}")
    chain_metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Account(chain_id=CHAIN, address=CHECKSUMMED, balance=1000, nonce=0))
        session.add(_lp("liq_route", 42_000))
        session.commit()
    eng.dispose()
    resp = client.get(f"/rpc/balance/{LOWER}?chain_id={CHAIN}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["liquidity_staked"] == 42_000
    assert body["total_balance"] == 1000 + 42_000
