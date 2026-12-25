"""#4888 — naive header timestamp must not crash v18+ liquidity apply on import.

Live incident (test mesh, Game 3 S01): the blocks-range RPC serves header
timestamps without a tz offset (``2026-12-19T08:53:10.058845`` — SQLite drops
tzinfo on storage). The bulk-sync import path parsed that into a naive
datetime and handed it to the v18+ deterministic apply as ``block_time``;
``_realize_fixed_apy`` then subtracted it from the tz-aware
``stake.created_at`` → ``TypeError: can't subtract offset-naive and
offset-aware datetimes``. ``aitbc-test-drill`` retried block 76 forever and
stayed stuck at height 75 while the rest of the mesh moved on.

These pins drive the real ``ChainSync.import_block`` with the exact JSON
shape bulk sync delivers — a naive ISO timestamp — for blocks carrying
LIQUIDITY_CLAIM and LIQUIDITY_WITHDRAW, the two transitions that read
``block_time`` as ``now``. Two further pins call ``apply_liquidity_*``
directly with a naive ``block_time`` — the non-import caller shape
(proposer repair re-apply hands DB-read naive rows to the same gate).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from aitbc_chain.base_models import Account, Block, LiquidityPool, LiquidityStake, Transaction, _to_ait_address
from aitbc_chain.config import settings as chain_settings
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.database import prod_parity_sessionmaker
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.liquidity import pool_emission_address, pool_main_address
from aitbc_chain.state.liquidity_transition import apply_liquidity_claim, apply_liquidity_withdraw
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

from .golden import profiles
from .test_importer_recipient_precreation import ADDR_A, CHAIN, KEY_A, _signed_tx

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HEIGHT = 1
STAKED = 36_000_000
STAKE_ID = "liq_4888_pin"


@pytest.fixture(autouse=True)
def _v24_armed():
    snap = {a: getattr(chain_settings, a) for a in profiles.GATE_ATTRS}
    profiles.apply_profile(chain_settings, "gates1")
    yield
    for attr, val in snap.items():
        setattr(chain_settings, attr, val)


def _make_db(tmp_path, name: str):
    db_path = tmp_path / name / "chain.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 30})
    chain_metadata.create_all(engine)
    factory = prod_parity_sessionmaker(engine)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(pool_main_address()), balance=STAKED * 2, nonce=0))
        # #5068: a withdraw during an emission shortfall now refuses at v35+ —
        # the shortfall shape these tests carried incidentally. Their subject
        # is naive-timestamp normalization, so emission is funded: the
        # realize body still runs end-to-end (the APY accrues positive), the
        # withdraw succeeds, and the timestamp path is what stays pinned.
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(pool_emission_address()), balance=10**9, nonce=0))
        session.add(
            Block(
                chain_id=CHAIN,
                height=0,
                hash="0x" + "00" * 32,
                parent_hash="0x00",
                proposer="genesis",
                timestamp=T0,
                tx_count=0,
            )
        )
        session.add(
            LiquidityPool(
                pool_id="main",
                chain_id=CHAIN,
                token="AIT",
                total_staked=STAKED,
                reward_per_share=Decimal("0"),
                status="active",
            )
        )
        session.add(
            LiquidityStake(
                stake_id=STAKE_ID,
                chain_id=CHAIN,
                pool_id="main",
                address=_to_ait_address(ADDR_A),
                amount=STAKED,
                lock_days=30,
                # Unlocked relative to the block timestamp (T0 + 1h).
                locked_until=T0 - timedelta(hours=1),
                reward_per_share_at_stake=Decimal("0"),
                rewards_claimed=0,
                status="active",
                # One hour before the block timestamp: fixed APY computes a
                # positive amount, so _realize_fixed_apy runs its full body
                # (emission shortfall -> 0) instead of short-circuiting.
                created_at=T0,
            )
        )
        session.commit()
    return engine, factory


def _liquidity_tx(nonce: int, tx_type: str, tx_hash: str) -> dict[str, Any]:
    return _signed_tx(
        KEY_A,
        ADDR_A,
        nonce,
        tx_type=tx_type,
        amount=0,
        fee=100,
        to=ADDR_A,
        payload={"pool_id": "main", "stake_id": STAKE_ID},
        tx_hash=tx_hash,
    )


# #5320: v52 (#5293) makes state-root presence in the header consensus-mandatory
# on import — even when root comparison is deliberately skipped — and the
# gates1 fixture now arms v52+ at height 1 (GATE_ATTRS grew v51-v54 in #5317).
# These harnesses skip root *comparison* by design (their subject is elsewhere
# and an honest post-state root cannot be precomputed), so the blocks carry a
# presence-satisfying placeholder, threaded through the hash exactly like a
# real root. Anything non-empty passes presence (both the account root and the v14 aux root, required pairwise from v52); comparison stays skipped.
_STATE_ROOT = "0x" + "57" * 32
_AUX_STATE_ROOT = "0x" + "a7" * 32


def _block(txs: list[dict[str, Any]], *, naive: bool) -> dict[str, Any]:
    # The shape the blocks-range RPC actually serves: SQLite stores the
    # header timestamp tz-naive, so ``isoformat()`` emits no offset.
    ts_dt = T0 + timedelta(hours=1)
    ts = (ts_dt.replace(tzinfo=None) if naive else ts_dt).isoformat()
    parent = "0x" + "00" * 32
    h = compute_block_hash(CHAIN, HEIGHT, parent, ts, [t["tx_hash"] for t in txs], ADDR_A, _STATE_ROOT, "", _AUX_STATE_ROOT)
    return {
        "chain_id": CHAIN,
        "height": HEIGHT,
        "hash": h,
        "parent_hash": parent,
        "proposer": ADDR_A,
        "timestamp": ts,
        "tx_count": len(txs),
        "state_root": _STATE_ROOT,
        "aux_state_root": _AUX_STATE_ROOT,
        "block_metadata": '{"state_transition_version": 24}',
        "signature": "",
        "transactions": txs,
    }


def _import(factory, block: dict[str, Any], txs: list[dict[str, Any]]):
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    return sync.import_block(block, transactions=txs, skip_state_root_validation=True)


def _tx_statuses(engine) -> dict[str, str]:
    with Session(engine) as session:
        return {t.tx_hash: t.status for t in session.exec(select(Transaction).where(Transaction.chain_id == CHAIN)).all()}


def test_liquidity_claim_block_with_naive_header_timestamp_imports(tmp_path):
    """The #4888 crash shape: v18+ LIQUIDITY_CLAIM applied against a naive
    ``block_time`` raised TypeError inside ``_realize_fixed_apy`` and the
    follower retried the block forever. Post-fix the block must import and
    the claim must apply."""
    engine, factory = _make_db(tmp_path, "claim-naive")
    tx = _liquidity_tx(0, "LIQUIDITY_CLAIM", "0xcc" + "00" * 31)
    res = _import(factory, _block([tx], naive=True), [tx])
    assert res.accepted, res.reason
    assert _tx_statuses(engine)[tx["tx_hash"]] == "confirmed"


def test_liquidity_withdraw_block_with_naive_header_timestamp_imports(tmp_path):
    """Same naive-timestamp crash class on the withdraw side:
    ``_withdraw_lock_error`` compares ``now`` against the tz-aware
    ``locked_until`` — naive ``now`` raised the same TypeError."""
    engine, factory = _make_db(tmp_path, "withdraw-naive")
    tx = _liquidity_tx(0, "LIQUIDITY_WITHDRAW", "0xdd" + "00" * 31)
    res = _import(factory, _block([tx], naive=True), [tx])
    assert res.accepted, res.reason
    assert _tx_statuses(engine)[tx["tx_hash"]] == "confirmed"
    with Session(engine) as session:
        stake = session.get(LiquidityStake, (STAKE_ID, CHAIN))
        assert stake is not None and stake.status == "withdrawn"


def test_liquidity_claim_block_with_aware_header_timestamp_still_imports(tmp_path):
    """Control: the offset-bearing timestamp shape (what an aware producer
    emits) must keep importing — the normalization is a no-op there."""
    engine, factory = _make_db(tmp_path, "claim-aware")
    tx = _liquidity_tx(0, "LIQUIDITY_CLAIM", "0xee" + "00" * 31)
    res = _import(factory, _block([tx], naive=False), [tx])
    assert res.accepted, res.reason
    assert _tx_statuses(engine)[tx["tx_hash"]] == "confirmed"


NAIVE_BLOCK_TIME = (T0 + timedelta(hours=1)).replace(tzinfo=None)


def _direct_tx_data() -> dict[str, Any]:
    return {
        "from": ADDR_A,
        "to": ADDR_A,
        "fee": 100,
        "payload": {"pool_id": "main", "stake_id": STAKE_ID},
    }


def test_v18_apply_time_direct_claim_normalizes_naive_block_time(tmp_path):
    """Pin-gap cover for the non-import layer (#4888): proposer repair
    re-apply (``poa_lifecycle``) and RPC estimate callers hand
    ``apply_liquidity_*`` a DB-read naive ``block_time`` straight into
    ``_v18_apply_time`` — the import-boundary pin never sees it. The
    transition must normalize naive→UTC itself; pre-fix this raised the
    same ``can't subtract offset-naive and offset-aware`` TypeError."""
    engine, _factory = _make_db(tmp_path, "claim-naive-direct")
    with Session(engine) as session:
        ok, msg = apply_liquidity_claim(
            session,
            CHAIN,
            _direct_tx_data(),
            "0x" + "f1" * 32,
            None,
            block_version=24,
            block_time=NAIVE_BLOCK_TIME,
        )
        assert ok, msg
        session.commit()


def test_v18_apply_time_direct_withdraw_normalizes_naive_block_time(tmp_path):
    """Same non-import pin on the withdraw side: ``_withdraw_lock_error``
    compares ``now`` against the aware ``locked_until`` — naive ``now``
    raised ``can't compare offset-naive and offset-aware``."""
    engine, _factory = _make_db(tmp_path, "withdraw-naive-direct")
    with Session(engine) as session:
        ok, msg = apply_liquidity_withdraw(
            session,
            CHAIN,
            _direct_tx_data(),
            "0x" + "f2" * 32,
            None,
            block_version=24,
            block_time=NAIVE_BLOCK_TIME,
        )
        assert ok, msg
        session.commit()
    with Session(engine) as session:
        stake = session.get(LiquidityStake, (STAKE_ID, CHAIN))
        assert stake is not None and stake.status == "withdrawn"
