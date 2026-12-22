"""Pin tests for #5031 (AUDIT-BN-PROTOCOL-AUTH-FEE-UNBOUND-1).

Two of the three arms:

- **Arm 1 — fee unbound.** Unsigned protocol transfers (STAKE_LOCK,
  STAKE_RELEASE, BOUNTY_*) are authorised by ``payload.auth``; nothing binds
  the envelope ``fee`` while apply debits ``value + fee`` from the payer, so
  one crafted release can burn the whole shared escrow. Post-fix: admission
  refuses ``fee != 0`` outright (node-local, immediate) and consensus
  validation refuses it from the v36 rung.
- **Arm 3 — partial release strands principal.** ``_load_claimed_locks`` only
  required the summed principal to *cover* the release value, so a 1-unit
  release against a 10-AIT lock sealed first, burned the lock as spent, and
  stranded the remaining principal forever. From v36 the release value must
  equal the exact sum of its named locks.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlalchemy import create_engine, text
from sqlmodel import Session

from aitbc_chain.base_models import Block, _to_ait_address
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Transaction
from aitbc_chain.rpc.utils import unsigned_protocol_transfer_admissible
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "test"
STAKER_KEY = keys.PrivateKey(b"\x11" * 32)
STAKER = STAKER_KEY.public_key.to_checksum_address()
from aitbc_chain.protocol_escrow import stake_escrow_address as _stake_escrow_address

ESCROW = _stake_escrow_address()
HEAD = 5000


def _sign(message: dict[str, Any], key: keys.PrivateKey = STAKER_KEY) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _auth(message: dict[str, Any]) -> dict[str, Any]:
    return {"signer": STAKER, "message": message, "signature": _sign(message)}


def _release(payload: dict[str, Any], *, value: int = 1000, fee: int = 0) -> dict[str, Any]:
    return {
        "from": ESCROW,
        "to": STAKER,
        "amount": value,
        "value": value,
        "fee": fee,
        "nonce": 0,
        "type": "STAKE_RELEASE",
        "payload": payload,
        "chain_id": CHAIN,
    }


def _release_auth(stake_id: str = "s1", *, amount: int = 1000) -> dict[str, Any]:
    # The honest signed-message shape the staking RPC verifies: lowercase
    # address, account nonce, fresh timestamp; v29+ validation additionally
    # requires the one-shot auth_nonce.
    message = {
        "address": STAKER.lower(),
        "stake_id": stake_id,
        "amount": amount,
        "chain_id": CHAIN,
        "action": "unstake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
        "auth_nonce": "pin-5031-nonce",
    }
    return _auth(message)


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(engine)
    now = datetime.now(UTC).isoformat()
    with Session(engine) as session:
        for addr, balance in ((STAKER, 10**9), (ESCROW, 10**9)):
            session.execute(
                text(
                    "INSERT INTO account (chain_id, address, balance, nonce, updated_at) "
                    "VALUES (:chain_id, :addr, :balance, 0, :now)"
                ),
                {"chain_id": CHAIN, "addr": _to_ait_address(addr), "balance": balance, "now": now},
            )
        for h in range(HEAD - 100, HEAD + 1):
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=h,
                    hash=f"0x{h:064x}",
                    parent_hash=f"0x{h - 1:064x}",
                    proposer="0x" + "0" * 40,
                )
            )
        session.commit()
    yield engine
    engine.dispose()


def _add_lock(session: Session, tx_hash: str, *, value: int = 1000, height: int = HEAD - 50) -> None:
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            block_height=height,
            sender=STAKER,
            recipient=ESCROW,
            payload={"stake_id": "s1"},
            value=value,
            fee=0,
            nonce=0,
            type="STAKE_LOCK",
            status="confirmed",
        )
    )


def _validate(engine, tx, *, block_version: int) -> tuple[bool, str]:
    with Session(engine) as session:
        return StateTransition().validate_transaction(
            session, CHAIN, tx, tx.get("_hash", "0xrel1"), block_version=block_version
        )


# ---------------------------------------------------------------- arm 3 pins


def test_v36_partial_release_refused(engine):
    """The audit's stranding attack: a 1-unit release naming a 1000-unit lock
    must be refused at v36 — post-fix the release must equal the exact sum."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release({"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth(amount=1)}, value=1)
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is False, "partial release accepted at v36 — the stranding attack survives"
    assert "exact" in msg or "sum" in msg or "exceeds" in msg or "must equal" in msg


def test_v36_exact_sum_release_accepted(engine):
    """Control: releasing exactly the locked principal still validates."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release({"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()}, value=1000)
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is True, msg


def test_v36_multi_lock_exact_sum_accepted(engine):
    """The honest top-up shape: two locks summing exactly to the release."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        _add_lock(session, "0xlock2", value=500)
        session.commit()
    tx = _release({"stake_id": "s1", "lock_tx_hashes": ["0xlock1", "0xlock2"], "auth": _release_auth(amount=1500)}, value=1500)
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is True, msg


def test_v36_multi_lock_partial_refused(engine):
    """Naming two locks but releasing less than their sum is the same attack."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        _add_lock(session, "0xlock2", value=500)
        session.commit()
    tx = _release({"stake_id": "s1", "lock_tx_hashes": ["0xlock1", "0xlock2"], "auth": _release_auth()}, value=1000)
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is False, "multi-lock partial release accepted at v36"


def test_pre_v36_partial_release_replays(engine):
    """Below the rung the cover-check semantics replay byte-identically —
    a partial release that history could contain must still validate."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release({"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth(amount=1)}, value=1)
    ok, msg = _validate(engine, tx, block_version=35)
    assert ok is True, f"pre-rung replay diverged: {msg}"


# ---------------------------------------------------------------- arm 1 pins


def test_admission_refuses_fee_bearing_protocol_transfer():
    """Node-local and immediate: the mempool/gossip admissibility gate refuses
    an unsigned authed protocol transfer carrying any fee — no rung needed."""
    tx = _release(
        {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
        value=1000,
        fee=40_000,
    )
    assert unsigned_protocol_transfer_admissible(tx) is False, "fee-bearing authed transfer admissible"


def test_admission_refuses_fractional_and_typed_fees():
    """int()-truncation must not smuggle a sub-unit fee past the gate."""
    for bad_fee in (0.5, 1, True, "40"):
        tx = _release(
            {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
            value=1000,
            fee=bad_fee,
        )
        assert unsigned_protocol_transfer_admissible(tx) is False, f"fee {bad_fee!r} admissible"


def test_admission_accepts_zero_fee_control():
    tx = _release(
        {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
        value=1000,
        fee=0,
    )
    assert unsigned_protocol_transfer_admissible(tx) is True


def test_v36_validation_refuses_fee_bearing_release(engine):
    """Consensus backstop at the rung: even if admission is bypassed, a
    fee-bearing unsigned protocol transfer cannot validate into a block."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release(
        {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
        value=1000,
        fee=40_000,
    )
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is False, "fee-bearing release validated at v36 — the escrow-burn survives"
    assert "fee" in msg.lower()


def test_v36_validation_accepts_zero_fee_release(engine):
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release(
        {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
        value=1000,
        fee=0,
    )
    ok, msg = _validate(engine, tx, block_version=36)
    assert ok is True, msg


def test_pre_v36_fee_bearing_release_replays(engine):
    """Replay fidelity: pre-rung validation does not refuse the fee."""
    with Session(engine) as session:
        _add_lock(session, "0xlock1", value=1000)
        session.commit()
    tx = _release(
        {"stake_id": "s1", "lock_tx_hashes": ["0xlock1"], "auth": _release_auth()},
        value=1000,
        fee=40_000,
    )
    ok, msg = _validate(engine, tx, block_version=35)
    assert ok is True, f"pre-rung replay diverged: {msg}"


# ---------------------------------------------------------------- arm 2 pins


def _lock_tx(payload: dict[str, Any], *, value: int = 1000, fee: int = 0) -> dict[str, Any]:
    return {
        "from": STAKER,
        "to": ESCROW,
        "amount": value,
        "value": value,
        "fee": fee,
        "nonce": 0,
        "type": "STAKE_LOCK",
        "payload": payload,
        "chain_id": CHAIN,
    }


def _lock_auth(*, amount: int = 1000, lock_days: int | None = 30) -> dict[str, Any]:
    message = {
        "address": STAKER.lower(),
        "amount": amount,
        "chain_id": CHAIN,
        "action": "stake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
        "auth_nonce": "pin-5031-lock-nonce",
    }
    if lock_days is not None:
        message["lock_days"] = lock_days
    return _auth(message)


def test_lock_days_reenvelope_refused(engine):
    """The audit's griefing attack: a captured stake auth signed with
    lock_days=30 re-enveloped with lock_days=3650 must not validate."""
    auth = _lock_auth(lock_days=30)
    tx = _lock_tx({"stake_id": "s1", "lock_days": 3650, "auth": auth})
    with Session(engine) as session:
        ok, msg = StateTransition().validate_transaction(session, CHAIN, tx, "0xlock-grief", block_version=36)
    assert ok is False, "re-enveloped lock_days validated — the griefing attack survives"


def test_lock_days_reenvelope_refused_at_admission():
    """Same attack at the node-local intake — refused before any mempool."""
    auth = _lock_auth(lock_days=30)
    tx = _lock_tx({"stake_id": "s1", "lock_days": 3650, "auth": auth})
    assert unsigned_protocol_transfer_admissible(tx) is False


def test_lock_days_matching_accepted(engine):
    """Control: the honest envelope — signed lock_days matches the payload."""
    auth = _lock_auth(lock_days=30)
    tx = _lock_tx({"stake_id": "s1", "lock_days": 30, "auth": auth})
    with Session(engine) as session:
        ok, msg = StateTransition().validate_transaction(session, CHAIN, tx, "0xlock-honest", block_version=36)
    assert ok is True, msg


def test_lock_days_legacy_auth_still_admissible(engine):
    """Compat residue, deliberate: auths signed before the binding carry no
    lock_days and stay admissible (they expire inside the freshness window).
    This pin documents the accepted pre-rung shape — tightening it is a
    separate operator decision, not part of this row."""
    auth = _lock_auth(lock_days=None)
    tx = _lock_tx({"stake_id": "s1", "lock_days": 30, "auth": auth})
    with Session(engine) as session:
        ok, msg = StateTransition().validate_transaction(session, CHAIN, tx, "0xlock-legacy", block_version=36)
    assert ok is True, f"legacy auth broke — rollout compat regressed: {msg}"
