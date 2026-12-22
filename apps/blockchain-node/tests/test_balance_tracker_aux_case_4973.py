"""DEFECT-BALANCE-AUX-CASE-MISS-1 (#4973) — reproduction pins.

Live proof on #4971 (bc-2): ``GET /rpc/balance/0x08aB…435`` reports
``staked: 0`` while the account table holds an active ``stake`` row of
1,800,000 units stored EIP-55 checksummed. ``Stake.address`` and
``CrossChainTransfer.sender`` are verbatim ``str`` columns (no
``EvmAddress`` decorator), and both queries compared ``column == address``
against the lowercased RPC input — an exact-match miss on every
checksummed row. ``/rpc/balance/notanaddress`` answered 200 zero-fill
instead of refusing like the sibling account routes.

Pins:

- breakdown + reconcile count ``stake`` rows across case spellings,
  in both storage directions (EIP-55 stored / lowercase query and the
  reverse — the ``lower(col).in_(address_spellings(...))`` contract the
  Transaction queries already use, V23-65);
- ``bridge_locked`` gets the same case-insensitive match — today it is
  only accidentally correct because ``cross_chain_transfer.sender`` rows
  happen to be stored lowercase;
- ``/rpc/balance/{a}`` and ``/rpc/balance/{a}/reconcile`` refuse
  malformed addresses with 400 instead of 200 zero-fill, while a valid
  but unknown address keeps its 200 zero-fill contract.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from aitbc_chain.app import create_app
from aitbc_chain.base_models import Account
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import CrossChainTransfer, Stake
from aitbc_chain.services.balance_tracker import BalanceTracker
from aitbc.constants import DATA_DIR

CHAIN = "bc-2.test"
# The live S99 evidence wallet — stored EIP-55, queried lowercase.
CHECKSUMMED = "0x08aB801150eF3496344cFA78fe025c3B48Caf435"
LOWER = "0x08ab801150ef3496344cfa78fe025c3b48caf435"
OTHER = "0x" + "11" * 20
OTHER_LOWER = OTHER.lower()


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


def _account(balance: int = 1000) -> Account:
    return Account(chain_id=CHAIN, address=CHECKSUMMED, balance=balance, nonce=0)


def _backing_lock(engine, *, chain_id: str, address: str, amount: int) -> None:
    """Post-#5075 counting requires a sealed backing lock — seed one via the
    legacy payload match once the row's id exists."""
    from eth_utils import keccak
    from sqlmodel import select

    from aitbc_chain.base_models import Transaction

    with Session(engine) as session:
        row = session.exec(
            select(Stake).where(Stake.chain_id == chain_id, Stake.address == address, Stake.amount == amount)
        ).first()
        session.add(
            Transaction(
                chain_id=chain_id,
                tx_hash="0x" + keccak(f"backing-{row.id}".encode()).hex()[:64],
                block_height=100,
                sender=CHECKSUMMED,
                recipient="0x" + "00" * 19 + "01",
                value=amount,
                type="STAKE_LOCK",
                status="confirmed",
                payload={"stake_id": str(row.id), "lock_days": 30},
            )
        )
        session.commit()


def test_breakdown_counts_checksummed_stake_for_lowercase_query(engine):
    """The live defect: EIP-55 stake row + lowercased RPC input → staked: 0."""
    stake = Stake(
        chain_id=CHAIN,
        address=CHECKSUMMED,
        amount=1_800_000,
        locked_until=datetime(2030, 1, 1, tzinfo=UTC),
        status="active",
    )
    _seed(engine, _account(), stake)
    _backing_lock(engine, chain_id=CHAIN, address=CHECKSUMMED, amount=1_800_000)
    breakdown = _tracker(engine).get_balance_breakdown(LOWER, CHAIN)
    assert breakdown["staked"] == 1_800_000
    assert breakdown["total_balance"] == 1000 + 1_800_000


def test_breakdown_counts_lowercase_stored_stake_for_checksum_query(engine):
    """The reverse direction — a legacy/lowercase stored row must also match."""
    stake = Stake(chain_id=CHAIN, address=LOWER, amount=500, locked_until=datetime(2030, 1, 1, tzinfo=UTC), status="active")
    _seed(engine, _account(), stake)
    _backing_lock(engine, chain_id=CHAIN, address=LOWER, amount=500)
    breakdown = _tracker(engine).get_balance_breakdown(CHECKSUMMED, CHAIN)
    assert breakdown["staked"] == 500


def test_breakdown_ignores_inactive_stake(engine):
    _seed(
        engine,
        _account(),
        Stake(
            chain_id=CHAIN, address=CHECKSUMMED, amount=700, locked_until=datetime(2030, 1, 1, tzinfo=UTC), status="withdrawn"
        ),
    )
    breakdown = _tracker(engine).get_balance_breakdown(LOWER, CHAIN)
    assert breakdown["staked"] == 0


def test_reconcile_total_staked_is_case_insensitive(engine):
    stake = Stake(
        chain_id=CHAIN,
        address=CHECKSUMMED,
        amount=1_800_000,
        locked_until=datetime(2030, 1, 1, tzinfo=UTC),
        status="active",
    )
    _seed(engine, _account(), stake)
    _backing_lock(engine, chain_id=CHAIN, address=CHECKSUMMED, amount=1_800_000)
    result = _tracker(engine).reconcile_balance(LOWER, CHAIN)
    assert result["components"]["total_staked"] == 1_800_000


def test_breakdown_bridge_locked_is_case_insensitive(engine):
    """cross_chain_transfer.sender is verbatim too — correct today only by
    accident of lowercase storage; pin both storage spellings."""
    _seed(
        engine,
        _account(),
        CrossChainTransfer(
            transfer_id="t1",
            source_chain=CHAIN,
            target_chain="eth-mainnet",
            sender=LOWER,
            recipient=OTHER,
            amount=4242,
            status="pending",
        ),
        CrossChainTransfer(
            transfer_id="t2",
            source_chain=CHAIN,
            target_chain="eth-mainnet",
            sender=CHECKSUMMED,
            recipient=OTHER,
            amount=1111,
            status="pending",
        ),
    )
    breakdown = _tracker(engine).get_balance_breakdown(LOWER, CHAIN)
    assert breakdown["bridge_locked"] == 4242 + 1111


def test_breakdown_valid_but_unknown_address_still_zero_fills(engine):
    """A well-formed address with no rows keeps the 200 zero-fill contract —
    only malformed input is refused (at the RPC boundary)."""
    breakdown = _tracker(engine).get_balance_breakdown(OTHER_LOWER, CHAIN)
    assert breakdown["available_balance"] == 0
    assert breakdown["staked"] == 0
    assert breakdown["total_balance"] == 0


# --- RPC surface: malformed input refuses instead of 200 zero-fill ---------


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


@pytest.mark.parametrize(
    "bad",
    ["notanaddress", "0x1234", "0x" + "zz" * 20, "0x" + "ab" * 21],
)
def test_balance_route_refuses_malformed_address(client, bad):
    resp = client.get(f"/rpc/balance/{bad}?chain_id={CHAIN}")
    assert resp.status_code == 400
    assert "Invalid account address" in resp.json()["detail"]


@pytest.mark.parametrize("bad", ["notanaddress", "0x1234", "0x" + "zz" * 20])
def test_balance_reconcile_route_refuses_malformed_address(client, bad):
    resp = client.get(f"/rpc/balance/{bad}/reconcile?chain_id={CHAIN}")
    assert resp.status_code == 400


def test_balance_route_valid_unknown_address_still_answers(client):
    """Unknown-but-valid keeps its contract: 200 with zeroed components.
    The test chain db is materialized empty so the tracker has tables to read."""
    db_path = DATA_DIR / "data" / CHAIN / "chain.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(f"sqlite:///{db_path}")
    chain_metadata.create_all(eng)
    eng.dispose()
    resp = client.get(f"/rpc/balance/{OTHER_LOWER}?chain_id={CHAIN}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["staked"] == 0
    assert body["available_balance"] == 0
