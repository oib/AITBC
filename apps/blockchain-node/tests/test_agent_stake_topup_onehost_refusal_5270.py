# #5270 pins — a top-up is written off only when a block on the chain shows the refusal.

# #5227 taught the phantom-topup repair to read death from the durable
# ``rejected`` Transaction row, on the premise that such a row exists only
# after consensus offered the exact hash in a sealed block and refused it.
# That premise is false: when a validator's block attempt ends WITHOUT a block,
# ``_abort_apply_invalid`` / ``_persist_rejections_after_abort`` commit the same
# row shape standalone, on that host only. The other validators never hear of
# it and keep the top-up in their pools. Completing on the aborting host then
# writes the top-up off, the stake pays out short, the row flips terminal —
# and the second validator can still seal the lock afterwards, stranding the
# delta in the keyless escrow forever.

# The auditor's done-when: a top-up is only written off when a block on the
# chain shows the refusal (or when it can no longer enter a block anywhere).
# The chain-attested shape exists: since #1248 the proposer stamps apply-time
# rejections into the sealed block's ``rejected_txs`` metadata, importers
# replicate the verdict onto every host, and the eviction follows it — the
# refusal that is genuinely network-wide. These pins seed abort-artifact rows
# exactly as the abort path writes them and prove the repair reads the blocks,
# not the rows.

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
SID = "stake-5270"
PRINCIPAL = 36_000_000
TOPUP = 3_600_000
LOCK_HASH = "0x" + "aa" * 32
TOPUP_HASH = "0x" + "bb" * 32
TOPUP2_HASH = "0x" + "cc" * 32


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
    tx_metadata: str | None = None,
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
                tx_metadata=tx_metadata,
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def _abort_shape_metadata(height: int) -> str:
    """Exactly what ``_rejection_metadata`` writes for abort-path rows (#669):

    the same JSON shape the success path uses — indistinguishable in the
    transaction table, which is the whole defect.
    """
    return json.dumps(
        {
            "rejected_reason": "insufficient balance for the lock value",
            "rejected_at_height": height,
            "rejected_at": datetime.now(UTC).isoformat(),
        }
    )


def _seed_block(engine, *, height: int, rejected_hashes: list[str] | None = None, proposer: str = "validator-a") -> None:
    metadata = None
    if rejected_hashes is not None:
        metadata = json.dumps(
            {
                "rejected_txs": [
                    {"tx_hash": h, "sender": _to_ait_address(USER), "type": "STAKE_LOCK", "reason": "insufficient"}
                    for h in rejected_hashes
                ]
            }
        )
    with Session(engine) as session:
        session.add(
            Block(
                chain_id=CHAIN,
                height=height,
                hash="0x" + f"{height:064x}"[-64:],
                parent_hash="0x" + "00" * 32,
                proposer=proposer,
                timestamp=datetime.now(UTC),
                tx_count=0,
                block_metadata=metadata,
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


class TestAbortArtifactIsNotDeath:
    """Defect pins: the audit's one-host refusal must never write the top-up off."""

    def test_p1_abort_row_without_a_block_never_writes_off(self, engine, armed) -> None:
        # The audit verbatim: validator A's block attempt ends without a
        # block; A locally saves the rejected row. Validator B still carries
        # the top-up in its pool — invisible to A's chain.db, which is the
        # whole point — so nothing anywhere in the chain shows the refusal.
        # Completing on A must refuse and the recorded total must survive.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP
        assert not [q for q in armed if q["tx_type"] == "STAKE_RELEASE"]

    def test_p2_unrelated_block_at_the_abort_height_is_no_proof(self, engine, armed) -> None:
        # The near-miss discrimination: another validator DID seal height 101
        # (heights fill regardless of A's abort), but its metadata does not
        # name the hash. A verification that merely checks "a block exists at
        # the claimed height" would write the top-up off here — the chain
        # shows no such refusal.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_block(engine, height=101, rejected_hashes=[], proposer="validator-b")

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_p3_mixed_proof_all_or_nothing_survives(self, engine, armed) -> None:
        # One phantom chain-attested, the other abort-only: the write-off is
        # all-or-nothing over the missing set — the unproven hash blocks it.
        _seed_stake(engine, amount=PRINCIPAL + 2 * TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH, TOPUP2_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_tx(
            engine,
            tx_hash=TOPUP2_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_block(engine, height=101, rejected_hashes=[TOPUP_HASH], proposer="validator-b")

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + 2 * TOPUP


class TestChainAttestedRefusalWritesOff:
    """Controls: behavior correct before and after the fix."""

    def test_c1_sealed_refusal_still_writes_off(self, engine, armed) -> None:
        # The genuinely-dead shape: the refusal is stamped in a sealed block,
        # replicated to every host, the hash evicted network-wide — the
        # write-down fires and completion pays the confirmed total.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_block(engine, height=101, rejected_hashes=[TOPUP_HASH])

        result = _complete(PRINCIPAL)
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL
        row = _row(engine)
        assert row.amount == PRINCIPAL
        assert row.lock_tx_hashes == [LOCK_HASH]
        assert len([q for q in armed if q["tx_type"] == "STAKE_RELEASE"]) == 1

    def test_c2_evidence_at_another_height_still_counts(self, engine, armed) -> None:
        # The chain is the evidence, not the row: the verdict is read off
        # sealed blocks wherever they are — the row's claimed height is not
        # trusted, only the blocks' metadata is.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_block(engine, height=140, rejected_hashes=[TOPUP_HASH], proposer="validator-c")

        result = _complete(PRINCIPAL)
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL

    def test_c3_mempool_presence_dominates_even_chain_evidence(self, engine, armed, monkeypatch) -> None:
        # A lock still waiting in the mempool may yet seal — the probe
        # dominates every verdict shape, even a sealed refusal.
        _seed_stake(engine, amount=PRINCIPAL + TOPUP, recorded_hashes=[LOCK_HASH, TOPUP_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)
        _seed_tx(
            engine,
            tx_hash=TOPUP_HASH,
            value=TOPUP,
            status="rejected",
            block_height=None,
            tx_metadata=_abort_shape_metadata(height=101),
        )
        _seed_block(engine, height=101, rejected_hashes=[TOPUP_HASH])
        monkeypatch.setattr(agent_staking, "protocol_transfer_pending", lambda *a, **k: True)

        with pytest.raises(Exception) as excinfo:
            _complete(PRINCIPAL)
        _expect_409(excinfo)
        assert _row(engine).amount == PRINCIPAL + TOPUP

    def test_c4_clean_completion_unchanged(self, engine, armed) -> None:
        _seed_stake(engine, amount=PRINCIPAL, recorded_hashes=[LOCK_HASH])
        _seed_tx(engine, tx_hash=LOCK_HASH, value=PRINCIPAL)

        result = _complete(PRINCIPAL)
        assert result["success"] is True
        assert result["amount"] == PRINCIPAL
