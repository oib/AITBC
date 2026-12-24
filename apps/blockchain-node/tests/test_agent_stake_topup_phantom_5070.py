"""#5070 pins — a top-up that never seals must not block completion.

``_apply_agent_topup`` grows ``record.amount`` at queue time, before the
lock is in a block. A lock that never seals (the balance could not cover
it, so apply refused and dropped it) leaves the total inflated forever —
and completion's exact-sum lock selection refuses 409 "not fully
confirmed on-chain" permanently, stranding even the original principal in
the keyless escrow.

The auditor's direction: take the release amount from the confirmed locks
at completion. When the exact selection fails for want of value, and no
top-up lock for this row is still pending anywhere, the never-sealed
delta is provably dead — the record writes down to what the chain proves,
the dead hashes leave the recorded set, and the release spends exactly
the confirmed locks. A genuinely in-flight top-up keeps the honest
retryable refusal.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine
from sqlmodel.pool import StaticPool
from sqlalchemy.orm import sessionmaker

from aitbc_chain.base_models import AgentStakeRecord, Block, Transaction, _to_ait_address
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import agent_staking

CHAIN = "test"

USER_KEY = keys.PrivateKey(b"\x11" * 32)
USER = USER_KEY.public_key.to_checksum_address()
OP_KEY = keys.PrivateKey(b"\x33" * 32)
OP_ADDR = OP_KEY.public_key.to_checksum_address()
SID = "stake-5070"
PRINCIPAL = 36_000_000
TOPUP = 3_600_000
LOCK_HASH = "0x" + "aa" * 32
TOPUP_HASH = "0x" + "bb" * 32


def _sign(message: dict[str, Any], key: keys.PrivateKey) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _signed_body(fields: dict[str, Any]) -> dict[str, Any]:
    return {**fields, "signature": _sign(fields, OP_KEY)}


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def armed(engine, monkeypatch):
    monkeypatch.setenv("AGENT_ECONOMICS_OPERATOR_ADDRESS", OP_ADDR)
    factory = sessionmaker(class_=Session, bind=engine, expire_on_commit=False)

    @contextmanager
    def _session_scope(*args, **kwargs):
        with factory() as session:
            yield session

    monkeypatch.setattr(agent_staking, "session_scope", _session_scope)
    monkeypatch.setattr(agent_staking, "protocol_transfers_active", lambda *a, **k: True)
    queued: list[dict[str, Any]] = []

    def _queue(**kwargs):
        queued.append(kwargs)
        return "0x" + "ab" * 32

    monkeypatch.setattr(agent_staking, "queue_protocol_transfer", _queue)
    return queued


def _seed_stake(engine, *, amount: int, recorded_hashes: list[str] | None) -> None:
    with Session(engine) as session:
        session.add(
            AgentStakeRecord(
                chain_id=CHAIN,
                stake_id=SID,
                staker_address=_to_ait_address(USER),
                agent_wallet=_to_ait_address(USER),
                amount=amount,
                status="unbonding",
                lock_period=30,
                locked_until=datetime.now(UTC) - timedelta(days=1),
                lock_tx_hashes=recorded_hashes,
                created_at=datetime.now(UTC) - timedelta(days=40),
                updated_at=datetime.now(UTC) - timedelta(days=40),
            )
        )
        session.commit()


def _seed_lock(engine, *, tx_hash: str, value: int, confirmed: bool = True, rejected: bool = False) -> None:
    status = "confirmed" if confirmed else ("rejected" if rejected else "failed")
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                sender=_to_ait_address(USER),
                recipient=_to_ait_address("0x" + "99" * 20),
                type="STAKE_LOCK",
                value=value,
                status=status,
                block_height=42 if confirmed else None,
                payload={"agent_stake_id": SID, "lock_days": 30},
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def _seed_refusal_block(engine, *, height: int, tx_hash: str) -> None:
    """The chain-attested refusal shape (#5270): the proposer stamps apply-time
    rejections into the sealed block's ``rejected_txs`` metadata (#1248). A bare
    rejected row no longer writes anything off — abort paths write the same row
    with no block behind it — so the write-off pins seed the sealed evidence,
    exactly what a genuinely chain-refused top-up produces in reality.
    """
    with Session(engine) as session:
        session.add(
            Block(
                chain_id=CHAIN,
                height=height,
                hash="0x" + f"{height:064x}"[-64:],
                parent_hash="0x" + "00" * 32,
                proposer="validator-a",
                timestamp=datetime.now(UTC),
                tx_count=0,
                block_metadata=json.dumps(
                    {
                        "rejected_txs": [
                            {
                                "tx_hash": tx_hash,
                                "sender": _to_ait_address(USER),
                                "type": "STAKE_LOCK",
                                "reason": "refused at apply",
                            }
                        ]
                    }
                ),
            )
        )
        session.commit()


def _row(engine) -> AgentStakeRecord:
    from sqlmodel import select as _select

    with Session(engine) as session:
        row = session.exec(
            _select(AgentStakeRecord).where(AgentStakeRecord.chain_id == CHAIN, AgentStakeRecord.stake_id == SID)
        ).one()
        session.expunge(row)
        return row


def _complete_body(amount: int) -> dict[str, Any]:
    return _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": amount})


class TestPhantomTopupCompletion:
    def test_phantom_topup_does_not_block_completion(self, engine, armed) -> None:
        # The audit shape: principal locked and sealed, one top-up queued,
        # counted, and refused at apply — the chain carries the durable
        # rejected verdict sealed into a block (#5270: the write-off reads the
        # chain's own evidence; a bare row is none). The inflated total must not strand the
        # release. Completion fires, spending exactly the confirmed lock.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_lock(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_lock(engine, tx_hash=TOPUP_HASH, value=TOPUP, confirmed=False, rejected=True)
        _seed_refusal_block(engine, height=101, tx_hash=TOPUP_HASH)
        armed.clear()

        result = agent_staking.complete_agent_stake(
            Mock(),
            SID,
            _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
        )
        assert result["success"] is True
        assert result["status"] == "completed"
        assert result["amount"] == PRINCIPAL
        release = [q for q in armed if q["tx_type"] == "STAKE_RELEASE"]
        assert len(release) == 1
        assert release[0]["payload"]["lock_tx_hashes"] == [LOCK_HASH]

    def test_record_writes_down_to_the_confirmed_total(self, engine, armed) -> None:
        # The bookkeeping heals at completion: the phantom delta leaves the
        # record and the dead hash leaves the recorded set.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_lock(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_lock(engine, tx_hash=TOPUP_HASH, value=TOPUP, confirmed=False, rejected=True)
        _seed_refusal_block(engine, height=101, tx_hash=TOPUP_HASH)

        agent_staking.complete_agent_stake(
            Mock(),
            SID,
            _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
        )
        row = _row(engine)
        assert row.amount == PRINCIPAL
        assert row.lock_tx_hashes == [LOCK_HASH]

    def test_legacy_row_phantom_topup_refuses_conservatively(self, engine, armed) -> None:
        # #5227: legacy rows (NULL hash set) cannot attribute the missing
        # value to any exact hash, so no chain-attested death proof can ever
        # cover them — absence is no proof, however long it lasts. The
        # retryable refusal stands; resolution is a deliberate operator act.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=None)
        _seed_lock(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        with pytest.raises(Exception) as excinfo:
            agent_staking.complete_agent_stake(
                Mock(),
                SID,
                _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
            )
        assert getattr(excinfo.value, "status_code", None) == 409 or "409" in str(excinfo.value)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_pending_topup_keeps_the_retryable_refusal(self, engine, armed, monkeypatch) -> None:
        # Control: a top-up lock still in the mempool may yet seal — the
        # write-down must NOT fire, and the refusal stays honestly retryable.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_lock(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        monkeypatch.setattr(agent_staking, "protocol_transfer_pending", lambda *a, **k: True)

        with pytest.raises(Exception) as excinfo:
            agent_staking.complete_agent_stake(
                Mock(),
                SID,
                _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
            )
        assert "409" in str(excinfo.value) or getattr(excinfo.value, "status_code", None) == 409
        # No write-down happened.
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_clean_stake_completes_unchanged(self, engine, armed) -> None:
        # Control: no phantom — the exact same path as before, amount intact.
        _seed_stake(engine, amount=PRINCIPAL, recorded_hashes=[LOCK_HASH])
        _seed_lock(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        result = agent_staking.complete_agent_stake(
            Mock(),
            SID,
            _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
        )
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL

    def test_zero_confirmed_locks_is_not_repaired_into_a_zero_release(self, engine, armed) -> None:
        # Conservative edge: if NOTHING ever confirmed — not even the
        # principal — there is nothing to release; the refusal stands
        # rather than completing a zero-value payout.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])

        with pytest.raises(Exception) as excinfo:
            agent_staking.complete_agent_stake(
                Mock(),
                SID,
                _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": PRINCIPAL}),
            )
        assert getattr(excinfo.value, "status_code", None) == 409 or "409" in str(excinfo.value)
