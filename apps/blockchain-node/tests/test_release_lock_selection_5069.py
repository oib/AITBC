"""#5069 AUDIT-BN-RELEASE-LOCKS-BY-SHARED-ID-1 pins — release only the row's own locks.

``stake_id`` is a per-node sqlite PK and ``agent_stake_id`` a caller-chosen
string, so one owner can hold two stakes under the same number on two nodes.
Both release producers gathered every owner-sent lock carrying that number
and named them all in ``lock_tx_hashes`` — for ONE row's amount. Below v36
the release sealed, paid the row amount and burned BOTH locks as spent, the
second principal trapped in a keyless escrow forever. From v36 exact-sum
refuses the release at block time after the row already flipped.

The fix records the lock transaction hash on the stake row when the lock is
queued and releases exactly those; rows without it (legacy, or a commit that
died between queue and record) fall back to the unique exact-sum subset of
the owner-scoped candidates and refuse when zero or several subsets match.
A sealed release that consumed OTHER locks no longer counts as this row's
release, so the reused-number case stops squashing the new row.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi import HTTPException
from sqlmodel import Session, create_engine
from sqlmodel.pool import StaticPool
from sqlalchemy.orm import sessionmaker

from aitbc_chain.base_models import AgentStakeRecord, Stake, Transaction, _to_ait_address
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Account
from aitbc_chain.rpc import agent_staking, staking

CHAIN = "test"

USER_KEY = keys.PrivateKey(b"\x11" * 32)
USER = USER_KEY.public_key.to_checksum_address()
OP_KEY = keys.PrivateKey(b"\x33" * 32)
OP_ADDR = OP_KEY.public_key.to_checksum_address()
STAKE_ID = 5
SID = "stake-5069"
AMOUNT = 36_000_000


def _sign(message: dict[str, Any], key: keys.PrivateKey) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _unstake_body(stake_id: Any, *, nonce: int = 0) -> dict[str, Any]:
    message = {
        "address": USER.lower(),
        "chain_id": CHAIN,
        "action": "unstake",
        "nonce": nonce,
        "timestamp": time.time(),
        "stake_id": stake_id,
    }
    return {**message, "address": USER, "signature": _sign(message, USER_KEY)}


def _stake_body(amount: int = 1000, *, nonce: int = 0, lock_days: int = 30) -> dict[str, Any]:
    message = {
        "address": USER.lower(),
        "chain_id": CHAIN,
        "action": "stake",
        "nonce": nonce,
        "timestamp": time.time(),
        "amount": amount,
        "lock_days": lock_days,
    }
    return {**message, "address": USER, "signature": _sign(message, USER_KEY)}


def _agent_body(fields: dict[str, Any]) -> dict[str, Any]:
    return {**fields, "signature": _sign(fields, OP_KEY)}


@pytest.fixture(name="engine")
def engine_fixture():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def rpc_db(engine, monkeypatch):
    """Both rpc modules routed at the test engine, armed, queue spied."""

    factory = sessionmaker(class_=Session, bind=engine, expire_on_commit=False)

    @contextmanager
    def _session_scope(*args, **kwargs):
        with factory() as session:
            yield session

    monkeypatch.setattr(staking, "session_scope", _session_scope)
    monkeypatch.setattr(agent_staking, "session_scope", _session_scope)
    monkeypatch.setattr(agent_staking, "protocol_transfers_active", lambda *a, **k: True)
    monkeypatch.setattr(settings, "state_transition_v17_height", 1)
    monkeypatch.setenv("AGENT_ECONOMICS_OPERATOR_ADDRESS", OP_ADDR)
    queued: list[dict[str, Any]] = []
    counter = {"n": 0}

    def _fake_queue(**kwargs):
        queued.append(kwargs)
        counter["n"] += 1
        return "0x" + f"{counter['n']:064x}"

    monkeypatch.setattr(staking, "queue_protocol_transfer", _fake_queue)
    monkeypatch.setattr(agent_staking, "queue_protocol_transfer", _fake_queue)
    return engine, queued, monkeypatch


def _seed_account(engine, balance: int = 10**12, nonce: int = 0) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(USER), balance=balance, nonce=nonce))
        session.commit()


def _seed_stake(engine, *, amount: int = 1000, stake_id: int = STAKE_ID, status: str = "active", **extra: Any) -> int:
    with Session(engine) as session:
        kwargs: dict[str, Any] = {}
        if "lock_tx_hashes" in extra:
            # Structural pins: the column only exists post-fix — a TypeError
            # here IS the pre-fix failure, so pass it through honestly.
            kwargs["lock_tx_hashes"] = extra["lock_tx_hashes"]
        stake = Stake(
            id=stake_id,
            chain_id=CHAIN,
            address=USER,
            amount=amount,
            locked_until=datetime.now(UTC) - timedelta(days=1),
            status=status,
            **kwargs,
        )
        session.add(stake)
        session.commit()
        return stake_id


def _seed_agent_stake(engine, *, amount: int = AMOUNT, status: str = "active", **extra: Any) -> None:
    with Session(engine) as session:
        kwargs: dict[str, Any] = {}
        if "lock_tx_hashes" in extra:
            kwargs["lock_tx_hashes"] = extra["lock_tx_hashes"]
        session.add(
            AgentStakeRecord(
                chain_id=CHAIN,
                stake_id=SID,
                staker_address=_to_ait_address(USER),
                agent_wallet=_to_ait_address(USER),
                amount=amount,
                lock_period=30,
                locked_until=datetime.now(UTC) - timedelta(days=1),
                status=status,
                **kwargs,
            )
        )
        session.commit()


def _add_lock(
    session: Session,
    *,
    label: str,
    value: int,
    stake_id_payload: Any = STAKE_ID,
    key: str = "stake_id",
    sender: str = USER,
    height: int = 1,
) -> str:
    tx_hash = "0x" + keccak(f"5069-lock-{label}".encode()).hex()[:64]
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            block_height=height,
            sender=_to_ait_address(sender),
            recipient=staking.stake_escrow_address(),
            value=value,
            type="STAKE_LOCK",
            payload={key: str(stake_id_payload)},
        )
    )
    session.commit()
    return tx_hash


def _add_release(
    session: Session,
    *,
    label: str,
    lock_tx_hashes: list[str] | None = None,
    stake_id_payload: Any = STAKE_ID,
    key: str = "stake_id",
    recipient: str = USER,
) -> str:
    tx_hash = "0x" + keccak(f"5069-release-{label}".encode()).hex()[:64]
    payload: dict[str, Any] = {key: str(stake_id_payload)}
    if lock_tx_hashes is not None:
        payload["lock_tx_hashes"] = lock_tx_hashes
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            block_height=2,
            sender=staking.stake_escrow_address(),
            recipient=_to_ait_address(recipient),
            value=1000,
            type="STAKE_RELEASE",
            payload=payload,
        )
    )
    session.commit()
    return tx_hash


def _release_hashes(queued: list[dict[str, Any]]) -> list[str]:
    release = next(q for q in queued if q["tx_type"] == "STAKE_RELEASE")
    return list(release["payload"]["lock_tx_hashes"])


# ---------------------------------------------------------------------------
# Consensus stakes — legacy rows (no recorded hashes): exact-sum selection.
# These pins carry no schema dependency and decide the defect pre-fix.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_single_exact_lock_released(rpc_db):
    """Control: the normal one-lock row keeps releasing exactly its lock."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine)
    with Session(engine) as session:
        own = _add_lock(session, label="c-single", value=1000)
    queued.clear()

    result = staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))

    assert result["success"] is True
    assert _release_hashes(queued) == [own]


@pytest.mark.asyncio
async def test_legacy_second_lock_same_number_not_burned(rpc_db):
    """The audit's core repro: two active stakes of one owner share number 5
    across nodes — row amount 1000, locks 1000 + 1000. Both singletons sum
    exactly, so the legacy row is genuinely ambiguous and the release must
    REFUSE rather than burn one lock guessing — the row stays active and no
    release is emitted. (Recorded rows never hit this: they know their lock.)"""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=1000)
    with Session(engine) as session:
        _add_lock(session, label="shared-a", value=1000)
        _add_lock(session, label="shared-b", value=1000)
    queued.clear()

    with pytest.raises(HTTPException) as exc:
        staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))
    assert exc.value.status_code == 409
    assert not any(q["tx_type"] == "STAKE_RELEASE" for q in queued)
    assert _stake_status(engine, STAKE_ID) == "active"


@pytest.mark.asyncio
async def test_legacy_exact_sum_subset_chosen(rpc_db):
    """600 + 400 locked against a row of 600: only the 600 lock sums exactly."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=600)
    with Session(engine) as session:
        big = _add_lock(session, label="sub-600", value=600)
        _add_lock(session, label="sub-400", value=400)
    queued.clear()

    result = staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))

    assert result["success"] is True
    assert _release_hashes(queued) == [big]


@pytest.mark.asyncio
async def test_legacy_ambiguous_subsets_refused(rpc_db):
    """500 + 500 + 1000 against a row of 1000: {1000} and {500,500} both sum
    exactly — the release must refuse rather than guess and burn a set."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=1000)
    with Session(engine) as session:
        _add_lock(session, label="amb-500a", value=500)
        _add_lock(session, label="amb-500b", value=500)
        _add_lock(session, label="amb-1000", value=1000)
    queued.clear()

    with pytest.raises(HTTPException) as exc:
        staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))
    assert exc.value.status_code == 409
    assert not any(q["tx_type"] == "STAKE_RELEASE" for q in queued)
    assert _stake_status(engine, STAKE_ID) == "active"


@pytest.mark.asyncio
async def test_legacy_no_exact_subset_refused(rpc_db):
    """600 alone against a row of 1000: no subset sums exactly — refuse
    instead of queueing a release consensus would kill after the flip."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=1000)
    with Session(engine) as session:
        _add_lock(session, label="under-600", value=600)
    queued.clear()

    with pytest.raises(HTTPException) as exc:
        staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))
    assert exc.value.status_code == 409
    assert not any(q["tx_type"] == "STAKE_RELEASE" for q in queued)
    assert _stake_status(engine, STAKE_ID) == "active"


@pytest.mark.asyncio
async def test_reused_number_sealed_disjoint_release_does_not_squash_row(rpc_db):
    """The reused-number case: an old sealed release consumed OTHER locks
    under the same number. The new row's own lock is untouched, so its
    release must proceed — today the 409 path flips it withdrawn and pays
    nothing."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    with Session(engine) as session:
        old_lock = _add_lock(session, label="reused-old", value=1000)
        new_lock = _add_lock(session, label="reused-new", value=1000)
        _add_release(session, label="old-release", lock_tx_hashes=[old_lock])
    # The post-fix shape: the re-staked row recorded its own lock at queue
    # time, so the selection is exact and only the release-state scoping is
    # under test. (A legacy row in this shape is ambiguous and refuses.)
    _seed_stake(engine, amount=1000, lock_tx_hashes=[new_lock])
    queued.clear()

    result = staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))

    assert result["success"] is True
    assert _release_hashes(queued) == [new_lock]


@pytest.mark.asyncio
async def test_sealed_release_consuming_own_lock_still_heals(rpc_db):
    """Control: a sealed release that DID consume this row's lock means the
    payout happened — the row still heals withdrawn and refuses duplicate."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=1000)
    with Session(engine) as session:
        own = _add_lock(session, label="consumed-own", value=1000)
        _add_release(session, label="own-release", lock_tx_hashes=[own])
    queued.clear()

    with pytest.raises(HTTPException) as exc:
        staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))
    assert exc.value.status_code == 409
    assert _stake_status(engine, STAKE_ID) == "withdrawn"
    assert not any(q["tx_type"] == "STAKE_RELEASE" for q in queued)


def _stake_status(engine, stake_id: int) -> str:
    with Session(engine) as session:
        return str(session.get(Stake, stake_id).status)


# ---------------------------------------------------------------------------
# Recorded hashes — schema-carrying pins (post-fix structural).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stake_creation_records_lock_hash(rpc_db):
    """The creation path keeps the queued lock's hash on the row."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    queued.clear()

    result = staking.stake_tokens(request=Mock(), stake_data=_stake_body(1000))

    assert result["success"] is True
    lock_hash = result["transaction_hash"]
    with Session(engine) as session:
        row = session.get(Stake, result["stake_id"])
        assert row is not None
        assert list(row.lock_tx_hashes or []) == [lock_hash]


@pytest.mark.asyncio
async def test_recorded_row_releases_exactly_recorded_locks(rpc_db):
    """A row carrying its lock hash releases exactly it, even when a second
    owner lock shares the number — no disambiguation needed."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    with Session(engine) as session:
        own = _add_lock(session, label="rec-own", value=1000)
        _add_lock(session, label="rec-other", value=1000)
    _seed_stake(engine, amount=1000, lock_tx_hashes=[own])
    queued.clear()

    result = staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))

    assert result["success"] is True
    assert _release_hashes(queued) == [own]


@pytest.mark.asyncio
async def test_recorded_lock_not_yet_confirmed_retries(rpc_db):
    """A recorded hash with no sealed lock row yet is the same retryable
    409 the unconfirmed-lock path raises today."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    _seed_stake(engine, amount=1000, lock_tx_hashes=["0x" + "ff" * 32])
    queued.clear()

    with pytest.raises(HTTPException) as exc:
        staking.unstake_tokens(request=Mock(), unstake_data=_unstake_body(STAKE_ID))
    assert exc.value.status_code == 409
    assert not any(q["tx_type"] == "STAKE_RELEASE" for q in queued)
    assert _stake_status(engine, STAKE_ID) == "active"


# ---------------------------------------------------------------------------
# Agent stakes — same selection discipline on the completion path.
# ---------------------------------------------------------------------------


def _complete_body() -> dict[str, Any]:
    return _agent_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN})


def _create_body(stake_id: str = SID, amount: int = AMOUNT) -> dict[str, Any]:
    return _agent_body(
        {
            "stake_id": stake_id,
            "user_address": USER,
            "agent_wallet": USER,
            "amount": amount,
            "lock_period": 30,
            "chain_id": CHAIN,
        }
    )


def _seed_unbonded_agent_locks(engine, *specs: tuple[str, int]) -> list[str]:
    hashes = []
    with Session(engine) as session:
        for label, value in specs:
            hashes.append(_add_lock(session, label=label, value=value, stake_id_payload=SID, key="agent_stake_id"))
    return hashes


def _mark_unbonding(engine) -> None:
    """Drive the row into unbonding locally the way the unbond path leaves it."""
    with Session(engine) as session:
        row = session.exec(
            agent_staking.select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).first()
        row.status = "unbonding"
        session.add(row)
        session.commit()


@pytest.mark.asyncio
async def test_agent_creation_records_lock_hash(rpc_db):
    engine, queued, _m = rpc_db
    _seed_account(engine)
    queued.clear()

    result = agent_staking.create_agent_stake(request=Mock(), body=_create_body())

    assert result["success"] is True
    lock_hash = result["transaction_hash"]
    with Session(engine) as session:
        row = session.exec(
            agent_staking.select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).first()
        assert row is not None
        assert list(row.lock_tx_hashes or []) == [lock_hash]


@pytest.mark.asyncio
async def test_agent_topup_appends_lock_hash(rpc_db):
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-base", AMOUNT))
    _seed_agent_stake(engine, lock_tx_hashes=hashes)
    queued.clear()

    topup = _agent_body(
        {"stake_id": SID, "user_address": USER, "additional_amount": 1000, "chain_id": CHAIN, "request_id": "r1"}
    )
    result = agent_staking.add_to_agent_stake(request=Mock(), stake_id=SID, body=topup)

    assert result["success"] is True
    topup_hash = result["transaction_hash"]
    with Session(engine) as session:
        row = session.exec(
            agent_staking.select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).first()
        assert list(row.lock_tx_hashes or []) == hashes + [topup_hash]


@pytest.mark.asyncio
async def test_agent_complete_names_only_exact_locks(rpc_db):
    """Legacy agent row (no recorded hashes): a second owner lock under the
    same id must stay out of the release — the unique exact-sum subset is
    this row's own lock. (Equal-value collisions are genuinely ambiguous
    and refuse instead.)"""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-a", AMOUNT), ("agent-b", AMOUNT * 2))
    _seed_agent_stake(engine, amount=AMOUNT, status="unbonding")
    queued.clear()

    result = agent_staking.complete_agent_stake(request=Mock(), stake_id=SID, body=_complete_body())

    assert result["success"] is True
    assert _release_hashes(queued) == [hashes[0]]


@pytest.mark.asyncio
async def test_agent_complete_recorded_locks_exact(rpc_db):
    """Recorded agent row: exactly the recorded locks are named even when a
    colliding second lock exists."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-rec-own", AMOUNT), ("agent-rec-other", AMOUNT))
    _seed_agent_stake(engine, amount=AMOUNT, status="unbonding", lock_tx_hashes=[hashes[0]])
    queued.clear()

    result = agent_staking.complete_agent_stake(request=Mock(), stake_id=SID, body=_complete_body())

    assert result["success"] is True
    assert _release_hashes(queued) == [hashes[0]]


@pytest.mark.asyncio
async def test_agent_complete_with_legit_topups_names_full_set(rpc_db):
    """Control: original + top-up locks sum exactly to the grown row amount —
    every one of them is released, just like today."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-legit-base", AMOUNT), ("agent-legit-top", 1000))
    _seed_agent_stake(engine, amount=AMOUNT + 1000, status="unbonding", lock_tx_hashes=hashes)
    queued.clear()

    result = agent_staking.complete_agent_stake(request=Mock(), stake_id=SID, body=_complete_body())

    assert result["success"] is True
    assert sorted(_release_hashes(queued)) == sorted(hashes)


@pytest.mark.asyncio
async def test_agent_complete_disjoint_sealed_release_does_not_block(rpc_db):
    """A sealed release consuming OTHER locks under the same caller-chosen id
    is not this row's completion — the row's own release must still build."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-guard-own", AMOUNT), ("agent-guard-other", AMOUNT))
    with Session(engine) as session:
        _add_release(session, label="other-release", lock_tx_hashes=[hashes[1]], stake_id_payload=SID, key="agent_stake_id")
    _seed_agent_stake(engine, amount=AMOUNT, status="unbonding", lock_tx_hashes=[hashes[0]])
    queued.clear()

    result = agent_staking.complete_agent_stake(request=Mock(), stake_id=SID, body=_complete_body())

    assert result["success"] is True
    assert result.get("idempotent") is not True
    assert _release_hashes(queued) == [hashes[0]]


@pytest.mark.asyncio
async def test_agent_topup_reconcile_sealed_appends_hash(rpc_db):
    """The completeness invariant under reconcile: a top-up whose lock sealed
    while the row-save died settles the delta AND appends the sealed hash —
    never a partial set."""
    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-rec-base", AMOUNT))
    _seed_agent_stake(engine, amount=AMOUNT, lock_tx_hashes=hashes)
    # The orphaned top-up lock: sealed on-chain, never counted on the row.
    with Session(engine) as session:
        topup_hash = _add_lock(session, label="agent-rec-orphan", value=1000, stake_id_payload=SID, key="agent_stake_id")
    # rewrite the lock payload to carry additional_amount (the reconcile matcher)
    with Session(engine) as session:
        row_tx = session.exec(
            agent_staking.select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == topup_hash)
        ).first()
        row_tx.payload = {"agent_stake_id": SID, "additional_amount": 1000}
        session.add(row_tx)
        session.commit()
    queued.clear()

    body = _agent_body({"stake_id": SID, "user_address": USER, "additional_amount": 1000, "chain_id": CHAIN})
    result = agent_staking.add_to_agent_stake(request=Mock(), stake_id=SID, body=body)

    assert result["success"] is True
    with Session(engine) as session:
        row = session.exec(
            agent_staking.select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).first()
        assert int(row.amount) == AMOUNT + 1000
        assert list(row.lock_tx_hashes or []) == hashes + [topup_hash]


@pytest.mark.asyncio
async def test_agent_topup_reconcile_pending_resets_to_legacy(rpc_db):
    """A pending match's hash is unknowable to the reconcile — the row must
    drop to legacy NULL rather than carry a partial set that would refuse
    its release forever."""
    from aitbc_chain.mempool import get_mempool

    engine, queued, _m = rpc_db
    _seed_account(engine)
    hashes = _seed_unbonded_agent_locks(engine, ("agent-pend-base", AMOUNT))
    _seed_agent_stake(engine, amount=AMOUNT, lock_tx_hashes=hashes)
    # The orphaned top-up lives only in the mempool — never sealed.
    get_mempool().add(
        {
            "type": "STAKE_LOCK",
            "from": _to_ait_address(USER),
            "payload": {"agent_stake_id": SID, "additional_amount": 1000, "request_id": ""},
        },
        chain_id=CHAIN,
    )
    queued.clear()

    body = _agent_body({"stake_id": SID, "user_address": USER, "additional_amount": 1000, "chain_id": CHAIN})
    result = agent_staking.add_to_agent_stake(request=Mock(), stake_id=SID, body=body)

    assert result["success"] is True
    with Session(engine) as session:
        row = session.exec(
            agent_staking.select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).first()
        assert int(row.amount) == AMOUNT + 1000
        assert row.lock_tx_hashes is None
