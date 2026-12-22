"""#5075 pins — AUDIT-BN-STAKE-ROW-UNSEALED-1.

``stake_tokens`` commits the Stake row active, then queues the STAKE_LOCK.
A refused queue removes the row (#2630) — but nothing removes it when the
lock is later rejected at apply or evicted from the mempool, and every
counting site (get_staking_info, the balance tracker, cast_governance_vote)
sums active rows without requiring a confirmed lock. Live recon 22 Dec:
node0 shows 2.9 AIT of active stake that was never locked — phantom
consensus weight and phantom governance voting power.

Two fixes, per the audit:
  * count a stake only when its lock is confirmed — recorded-hash
    resolution first (#5069 rows), legacy payload+sender+amount match
    for rows predating recording;
  * close rows whose lock never landed — a phantom pass on the escrow
    precedent: positive proof revives/keeps, mempool-pending keeps,
    probe failure closes nothing, age horizon bounds the scan.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine
from sqlalchemy.pool import StaticPool

from aitbc_chain.base_models import Transaction, _to_ait_address
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account, GovernanceProposal, Stake
from aitbc_chain.rpc import staking as rpc_staking

CHAIN = "test"
VOTER_KEY = keys.PrivateKey(b"\x33" * 32)
VOTER = VOTER_KEY.public_key.to_checksum_address()
NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=3)
FRESH = NOW - timedelta(minutes=20)
LOCK_HASH = "0x" + "ab" * 32


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch) -> None:
    monkeypatch.setenv("AITBC_ENABLE_RATE_LIMITING", "false")


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


def _scope_for(engine):
    @contextmanager
    def _session_scope(*args, **kwargs):
        with Session(engine) as session:
            yield session

    return _session_scope


@pytest.fixture
def rpc_db(engine, monkeypatch):
    monkeypatch.setattr(rpc_staking, "session_scope", _scope_for(engine))
    return engine


def _seed_stake(
    engine,
    *,
    stake_id_hint: int | None = None,
    amount: int = 500,
    address: str = VOTER,
    status: str = "active",
    lock_tx_hashes: list[str] | None = None,
    created_at: datetime | None = None,
) -> int:
    with Session(engine) as session:
        row = Stake(
            chain_id=CHAIN,
            address=_to_ait_address(address),
            amount=amount,
            locked_until=NOW + timedelta(days=30),
            status=status,
            lock_tx_hashes=lock_tx_hashes,
        )
        if created_at is not None:
            row.created_at = created_at
        session.add(row)
        session.commit()
        session.refresh(row)
        return int(row.id)


def _seed_lock(
    engine,
    *,
    stake_id: int,
    amount: int = 500,
    sender: str = VOTER,
    status: str = "confirmed",
    tx_hash: str = LOCK_HASH,
    height: int | None = 100,
) -> None:
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                block_height=height,
                sender=_to_ait_address(sender),
                recipient="0x" + "00" * 19 + "01",
                value=amount,
                type="STAKE_LOCK",
                status=status,
                payload={"stake_id": str(stake_id), "lock_days": 30},
            )
        )
        session.commit()


def _staking_info(engine) -> dict[str, Any]:
    return rpc_staking.get_staking_info(Mock(), VOTER, CHAIN)


def _sign_message(message: dict, key: keys.PrivateKey = VOTER_KEY) -> str:
    encoded = json.dumps(message, sort_keys=True, separators=(",", ":")).encode()
    return key.sign_msg_hash(keccak(encoded)).to_hex()


def _vote_power(engine, stake_seed: dict[str, Any] | None = None) -> int:
    """Cast one vote and return the power it was counted with."""
    with Session(engine) as session:
        proposal = GovernanceProposal(
            chain_id=CHAIN,
            proposal_id="p1",
            proposer_address=VOTER,
            title="t",
            description="d",
            status="active",
            voting_starts=datetime.now(UTC),
            voting_ends=datetime.now(UTC),
            quorum_required=10**18,  # unreachable — the tally never flips the proposal
        )
        session.add(proposal)
        session.commit()
    body = {
        "chain_id": CHAIN,
        "proposal_id": "p1",
        "voter_address": VOTER,
        "vote_type": "for",
        "nonce": 7,
        "timestamp": time.time(),
    }
    body["signature"] = _sign_message(
        {
            "action": "voting",
            "chain_id": CHAIN,
            "voter_address": VOTER.lower(),
            "nonce": body["nonce"],
            "timestamp": body["timestamp"],
            "proposal_id": body["proposal_id"],
            "vote_type": body["vote_type"],
        }
    )
    result = rpc_staking.cast_governance_vote(Mock(), body)
    return int(result.get("voting_power", -1))


# --- counting: get_staking_info ---


def test_staking_info_excludes_unconfirmed_active_row(rpc_db):
    """The audit's defect: an active row whose lock never landed still reads
    as stake."""
    _seed_stake(rpc_db, amount=500)
    info = _staking_info(rpc_db)
    assert info["total_staked"] == 0, f"phantom row counted: {info['total_staked']}"
    assert info["active_stake_count"] == 0


def test_staking_info_counts_confirmed_backed_row(rpc_db):
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH])
    _seed_lock(rpc_db, stake_id=sid, amount=500)
    info = _staking_info(rpc_db)
    assert info["total_staked"] == 500, info
    assert info["active_stake_count"] == 1


def test_legacy_row_confirmed_by_payload_match(rpc_db):
    """Rows predating #5069 recording carry NULL lock_tx_hashes — the legacy
    payload+sender+amount match must still back them."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=None)
    _seed_lock(rpc_db, stake_id=sid, amount=500, tx_hash="0x" + "cd" * 32)
    info = _staking_info(rpc_db)
    assert info["total_staked"] == 500, info


def test_rejected_lock_does_not_back_row(rpc_db):
    """Even in the nastiest shape — a rejected writeback that somehow carries
    a height — rejection is not backing."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH])
    _seed_lock(rpc_db, stake_id=sid, amount=500, status="rejected", height=100)
    info = _staking_info(rpc_db)
    assert info["total_staked"] == 0, f"rejected lock backed the row: {info['total_staked']}"


def test_recorded_hash_backs_row_despite_payload_mismatch(rpc_db):
    """Post-#5069 resolution: the recorded hash is the row's lock even when the
    payload points elsewhere (the reused-number collision shape)."""
    _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH])
    _seed_lock(rpc_db, stake_id=999, amount=500, tx_hash=LOCK_HASH)
    info = _staking_info(rpc_db)
    assert info["total_staked"] == 500, info


# --- counting: governance voting power ---


def test_voting_power_excludes_unconfirmed_row(rpc_db):
    _seed_stake(rpc_db, amount=700)
    power = _vote_power(rpc_db)
    assert power == 0, f"phantom voting power: {power}"


def test_voting_power_counts_confirmed_row(rpc_db):
    sid = _seed_stake(rpc_db, amount=700, lock_tx_hashes=[LOCK_HASH])
    _seed_lock(rpc_db, stake_id=sid, amount=700)
    power = _vote_power(rpc_db)
    assert power == 700, power


# --- counting: balance tracker ---


def _breakdown(engine) -> dict[str, Any]:
    from aitbc_chain.services.balance_tracker import BalanceTracker

    tracker = BalanceTracker(session_factory=_scope_for(engine))
    return tracker.get_balance_breakdown(VOTER, CHAIN)


def test_balance_breakdown_excludes_unconfirmed_row(rpc_db):
    with Session(rpc_db) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(VOTER), balance=1000, nonce=0))
        session.commit()
    _seed_stake(rpc_db, amount=500)
    breakdown = _breakdown(rpc_db)
    assert breakdown["staked"] == 0, f"phantom in breakdown: {breakdown['staked']}"


def test_balance_breakdown_counts_confirmed_row(rpc_db):
    with Session(rpc_db) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(VOTER), balance=1000, nonce=0))
        session.commit()
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH])
    _seed_lock(rpc_db, stake_id=sid, amount=500)
    breakdown = _breakdown(rpc_db)
    assert breakdown["staked"] == 500, breakdown


# --- the phantom close pass ---


def _pass_module():
    from aitbc_chain.rpc import stake_phantom_sweeper as sps

    return sps


async def _run_pass(engine, monkeypatch, *, pending: "set[str] | None", now: datetime = NOW) -> dict[str, int]:
    sps = _pass_module()
    monkeypatch.setattr(sps, "session_scope", _scope_for(engine))
    monkeypatch.setattr(sps, "_proposer_pending_hashes", AsyncMock(return_value=pending))
    monkeypatch.setattr(sps.settings, "stake_phantom_min_age_seconds", 3600)
    monkeypatch.setattr(sps.settings, "stake_phantom_max_rows", 50)
    monkeypatch.setenv("STAKE_PHANTOM_PASS_ENABLED", "true")
    monkeypatch.delenv("STAKE_PHANTOM_PASS_DRY_RUN", raising=False)
    return await sps.stake_phantom_pass_once(now)


def _row_status(engine, stake_id: int) -> str:
    with Session(engine) as session:
        return str(session.get(Stake, stake_id).status)


@pytest.mark.asyncio
async def test_pass_voids_proven_dead_row(rpc_db, monkeypatch):
    """Old row, no confirmed lock, nothing pending — the lock is provably
    dead and the row closes void."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH], created_at=OLD)
    stats = await _run_pass(rpc_db, monkeypatch, pending=set())
    assert _row_status(rpc_db, sid) == "void", _row_status(rpc_db, sid)
    assert stats["voided"] == 1, stats


@pytest.mark.asyncio
async def test_pass_revives_late_sealed_row(rpc_db, monkeypatch):
    """Positive proof beats bookkeeping: a void row whose lock late-seals
    revives — otherwise the escrowed money would strand behind a dead row."""
    sid = _seed_stake(rpc_db, amount=500, status="void", lock_tx_hashes=[LOCK_HASH], created_at=OLD)
    _seed_lock(rpc_db, stake_id=sid, amount=500)
    stats = await _run_pass(rpc_db, monkeypatch, pending=set())
    assert _row_status(rpc_db, sid) == "active", _row_status(rpc_db, sid)
    assert stats["revived"] == 1, stats


@pytest.mark.asyncio
async def test_pass_keeps_row_with_pending_lock(rpc_db, monkeypatch):
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH], created_at=OLD)
    stats = await _run_pass(rpc_db, monkeypatch, pending={LOCK_HASH})
    assert _row_status(rpc_db, sid) == "active"
    assert stats["voided"] == 0, stats


@pytest.mark.asyncio
async def test_pass_skips_all_when_probe_fails(rpc_db, monkeypatch):
    """A None probe means mempool truth is unreadable — nothing can be
    proven dead, so nothing closes."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH], created_at=OLD)
    stats = await _run_pass(rpc_db, monkeypatch, pending=None)
    assert _row_status(rpc_db, sid) == "active"
    assert stats["voided"] == 0, stats


@pytest.mark.asyncio
async def test_pass_respects_age_horizon(rpc_db, monkeypatch):
    """A young row's lock may simply be in flight — the horizon keeps the
    pass from judging it."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH], created_at=FRESH)
    stats = await _run_pass(rpc_db, monkeypatch, pending=set())
    assert _row_status(rpc_db, sid) == "active"
    assert stats["voided"] == 0, stats


@pytest.mark.asyncio
async def test_pass_keeps_confirmed_row_alive(rpc_db, monkeypatch):
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=[LOCK_HASH], created_at=OLD)
    _seed_lock(rpc_db, stake_id=sid, amount=500)
    stats = await _run_pass(rpc_db, monkeypatch, pending=set())
    assert _row_status(rpc_db, sid) == "active"
    assert stats["voided"] == 0, stats


@pytest.mark.asyncio
async def test_pass_legacy_row_without_recorded_hash_voids_after_horizon(rpc_db, monkeypatch):
    """The live phantoms are exactly this shape: pre-#5069 rows carry NULL
    lock_tx_hashes, so no hash exists to probe — after the horizon the
    absent confirmed backing is proof enough, and the revival pass covers
    a late seal."""
    sid = _seed_stake(rpc_db, amount=500, lock_tx_hashes=None, created_at=OLD)
    stats = await _run_pass(rpc_db, monkeypatch, pending=set())
    assert _row_status(rpc_db, sid) == "void", _row_status(rpc_db, sid)
    assert stats["voided"] == 1, stats
