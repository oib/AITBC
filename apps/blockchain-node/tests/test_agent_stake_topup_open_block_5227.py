"""#5227 pins — absence is not death: only a chain-attested refusal writes a top-up off.

#5070's repair reads death from absence alone: the top-up lock is nowhere in
the mempool waiting-list, so the delta is written off and completion pays out
without it. But the proposer removes transactions from that list while it
builds a block — in between, an in-flight top-up is in neither place, the
write-down fires, completion pays the short total, and then the block seals
the lock: the top-up value strands in the keyless escrow forever.

The auditor's direction: write the top-up off only when it is provably dead —
being absent from the list is no proof, however long it lasts. These locks are
unsigned nonce-exempt protocol writes (the proposer rewrites their nonce at
apply), so no nonce-usurpation can bind them; the positive proof the chain can
actually attest is the durable ``rejected`` Transaction row — consensus itself
offered the exact hash in a sealed block and refused it. A hash without that
row — in-flight in the block being voted on, never pre-registered, pending
anywhere — keeps the honest retryable 409 and nothing is written down.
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
SID = "stake-5227"
PRINCIPAL = 36_000_000
TOPUP = 3_600_000
LOCK_HASH = "0x" + "aa" * 32
TOPUP_HASH = "0x" + "bb" * 32
TOPUP2_HASH = "0x" + "cc" * 32
FOREIGN_HASH = "0x" + "dd" * 32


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


def _seed_tx(
    engine,
    *,
    tx_hash: str,
    value: int,
    status: str = "confirmed",
    block_height: int | None = 42,
) -> None:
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
                block_height=block_height,
                payload={"agent_stake_id": SID, "lock_days": 30},
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def _seed_refusal_block(engine, *, height: int, tx_hash: str) -> None:
    """The chain-attested refusal shape (#5270): since #1248 the proposer stamps
    apply-time rejections into the sealed block's ``rejected_txs`` metadata. A bare
    rejected row no longer writes anything off — abort paths write the same row
    with no block behind it — so the write-off control seeds the sealed evidence,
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


def _complete(amount: int) -> dict[str, Any]:
    return agent_staking.complete_agent_stake(
        Mock(),
        SID,
        _signed_body({"stake_id": SID, "user_address": USER, "chain_id": CHAIN, "to": USER, "amount": amount}),
    )


def _expect_409(excinfo: Any) -> None:
    assert getattr(excinfo.value, "status_code", None) == 409 or "409" in str(excinfo.value)


class TestOpenBlockTopupRefusal:
    """Defect pins: without a chain-attested refusal the write-down must not fire."""

    def test_p1_inflight_topup_no_row_holds_the_409(self, engine, armed) -> None:
        # The audit verbatim: the top-up is inside the block being voted on —
        # no durable verdict exists for it anywhere. Completion must refuse
        # retryably and the recorded total must survive untouched.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP
        assert not [q for q in armed if q["tx_type"] == "STAKE_RELEASE"]

    def test_p2_pending_verdict_row_is_not_death(self, engine, armed) -> None:
        # A pre-inclusion row (no block_height, no verdict) is positive
        # evidence of NOTHING — the tx may still seal.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(engine, tx_hash=TOPUP_HASH, value=TOPUP, status="pending", block_height=None)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_p3_mixed_proof_all_or_nothing(self, engine, armed) -> None:
        # One phantom chain-refused, one unproven — the unproven one blocks
        # the write-off entirely.
        _seed_stake(engine, amount=PRINCIPAL + 2 * TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH, TOPUP2_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(engine, tx_hash=TOPUP_HASH, value=TOPUP, status="rejected", block_height=None)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + 2 * TOPUP

    def test_p4_legacy_row_cannot_prove_death(self, engine, armed) -> None:
        # Legacy rows carry no hash set — the missing value cannot be
        # attributed to any exact hash, so nothing can be proven dead.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=None)
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_p5_foreign_rejection_does_not_write_off(self, engine, armed) -> None:
        # A rejected row for some OTHER hash is not evidence about the
        # phantom — the proof is scoped to the exact missing hash.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(engine, tx_hash=FOREIGN_HASH, value=TOPUP, status="rejected", block_height=None)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP


class TestProvablyDeadWriteOff:
    """Controls: behavior correct before and after."""

    def test_c1_rejected_phantom_still_writes_off(self, engine, armed) -> None:
        # The really-lost shape: consensus refused the exact hash and the
        # refusal is stamped in a sealed block (#5270: the row alone is no
        # proof) — the write-down fires, completion pays the confirmed total,
        # and the dead hash leaves the recorded set.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(engine, tx_hash=TOPUP_HASH, value=TOPUP, status="rejected", block_height=None)
        _seed_refusal_block(engine, height=101, tx_hash=TOPUP_HASH)

        result = _complete(PRINCIPAL)
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL
        row = _row(engine)
        assert row.amount == PRINCIPAL
        assert row.lock_tx_hashes == [LOCK_HASH]
        release = [q for q in armed if q["tx_type"] == "STAKE_RELEASE"]
        assert len(release) == 1

    def test_c2_pending_in_mempool_keeps_the_refusal(self, engine, armed, monkeypatch) -> None:
        # A lock still waiting in the mempool may yet seal — the mempool
        # probe dominates any row shape, even a stale rejected verdict.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(engine, tx_hash=TOPUP_HASH, value=TOPUP, status="rejected", block_height=None)
        monkeypatch.setattr(agent_staking, "protocol_transfer_pending", lambda *a, **k: True)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_c3_zero_confirmed_is_never_repaired(self, engine, armed) -> None:
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)

    def test_c4_clean_completion_unchanged(self, engine, armed) -> None:
        _seed_stake(engine, amount=PRINCIPAL, recorded_hashes=[LOCK_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        result = _complete(PRINCIPAL)
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL
