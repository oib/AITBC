"""#5048 pins — AUDIT-BN-LOCK-RECIPIENT-UNCHECKED-1.

A stake/bounty lock that does not pay the protocol escrow must neither
validate nor count as locked principal. Pre-fix a crafted STAKE_LOCK with
``to = attacker`` (a self-transfer — the value never leaves the attacker's
control) still counted its full value toward STAKE_RELEASE principal,
draining real escrow funds; the same shape applied to BOUNTY_LOCK vs the
v30 outflow bound. Live-chain recon (2026-12-22): 37/37 stake locks and
31/31 bounty locks on bc-2 pay the correct escrow, zero on the island
chain — so the requirement is replay-safe ungated.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account, Transaction
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.protocol_escrow import bounty_escrow_address, stake_escrow_address
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "ait-test-5048"
OPERATOR_KEY = keys.PrivateKey(b"\x77" * 32)
OPERATOR = OPERATOR_KEY.public_key.to_checksum_address()
USER_KEY = keys.PrivateKey(b"\x88" * 32)
USER = USER_KEY.public_key.to_checksum_address()
ATTACKER_KEY = keys.PrivateKey(b"\xaa" * 32)
ATTACKER = ATTACKER_KEY.public_key.to_checksum_address()
STAKE_ESCROW = stake_escrow_address()
BOUNTY_ESCROW = bounty_escrow_address()


def _sign(message: dict[str, Any], key: keys.PrivateKey = OPERATOR_KEY) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _auth(message: dict[str, Any]) -> dict[str, Any]:
    return {"signer": OPERATOR, "message": message, "signature": _sign(message)}


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'lock-5048.db'}", echo=False)
    chain_metadata.create_all(eng)
    return eng


@pytest.fixture
def session(engine):
    s = Session(engine)
    for addr, bal in ((USER, 10**12), (ATTACKER, 10**12), (STAKE_ESCROW, 10**12), (BOUNTY_ESCROW, 10**12)):
        s.add(Account(chain_id=CHAIN, address=addr, balance=bal, nonce=0))
    s.commit()
    yield s
    s.close()


@pytest.fixture
def st():
    return StateTransition()


def _stake_lock_tx(*, to: str, amount: int = 1000, nonce: str = "lk-1") -> dict[str, Any]:
    message = {
        "user_address": USER,
        "amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": USER,
        "to": to,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_LOCK",
        "payload": {"auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _bounty_lock_tx(*, to: str, amount: int = 500, nonce: str = "lk-1") -> dict[str, Any]:
    message = {
        "bounty_id": "b-1",
        "user_address": USER,
        "reward_amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": USER,
        "to": to,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "BOUNTY_LOCK",
        "payload": {"bounty_id": "b-1", "auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _seal(session: Session, tx: dict[str, Any], tx_hash: str, height: int = 1) -> None:
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=tx_hash,
            block_height=height,
            sender=tx["from"],
            recipient=tx["to"],
            value=int(tx.get("value", tx.get("amount", 0))),
            type=str(tx.get("type")),
            status="confirmed",
            payload=tx.get("payload"),
        )
    )
    session.commit()


# --- layer 1: lock-time recipient requirement ---


def test_stake_lock_to_self_refused(st, session):
    """The audit's attack: a lock paying the sender themselves must not validate."""
    tx = _stake_lock_tx(to=USER)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xlock1", block_version=38, block_height=2)
    assert not ok, f"self-paying STAKE_LOCK validated: {why}"
    assert "escrow" in why.lower(), why


def test_stake_lock_to_attacker_refused(st, session):
    tx = _stake_lock_tx(to=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xlock2", block_version=38, block_height=2)
    assert not ok, f"attacker-paying STAKE_LOCK validated: {why}"


def test_stake_lock_to_escrow_passes(st, session):
    """Control: the honest shape must keep validating."""
    tx = _stake_lock_tx(to=STAKE_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xlock3", block_version=38, block_height=2)
    assert ok, f"honest STAKE_LOCK refused: {why}"


def test_bounty_lock_to_self_refused(st, session):
    tx = _bounty_lock_tx(to=USER)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xblock1", block_version=38, block_height=2)
    assert not ok, f"self-paying BOUNTY_LOCK validated: {why}"


def test_bounty_lock_to_escrow_passes(st, session):
    tx = _bounty_lock_tx(to=BOUNTY_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xblock2", block_version=38, block_height=2)
    assert ok, f"honest BOUNTY_LOCK refused: {why}"


# --- layer 2: only escrow-paying locks count as principal ---


def _release_tx(lock_hash: str, *, auth_nonce: str) -> dict[str, Any]:
    """Honest-shaped release envelope: the staker signs the unstake message
    (lowercase address, stake_id, amount, action, account nonce, timestamp,
    one-shot auth_nonce) exactly as the staking RPC verifies it."""
    from datetime import UTC, datetime

    message = {
        "address": USER.lower(),
        "stake_id": "s1",
        "amount": 1000,
        "chain_id": CHAIN,
        "action": "unstake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
        "auth_nonce": auth_nonce,
    }
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    sig = USER_KEY.sign_msg_hash(digest).to_hex()
    return {
        "from": STAKE_ESCROW,
        "to": USER,
        "amount": 1000,
        "value": 1000,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_RELEASE",
        "payload": {
            "stake_id": "s1",
            "lock_tx_hashes": [lock_hash],
            "auth": {"signer": USER, "message": message, "signature": sig},
        },
        "chain_id": CHAIN,
    }


def _seed_blocks(session: Session, upto: int = 200) -> None:
    from aitbc_chain.base_models import Block

    for h in range(1, upto + 1):
        session.add(
            Block(chain_id=CHAIN, height=h, hash=f"0x{h:064x}", parent_hash=f"0x{h - 1:064x}", proposer="0x" + "0" * 40)
        )
    session.commit()


def test_release_rejects_non_escrow_lock(st, session):
    """Even if a bad lock exists in history, a release must not count it."""
    _seed_blocks(session)
    bad_lock = _stake_lock_tx(to=USER, amount=1000)
    _seal(session, bad_lock, "0xbadlock", height=1)
    release = _release_tx("0xbadlock", auth_nonce="rel-1")
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xrel1", block_version=38, block_height=201)
    assert not ok, f"release counting a non-escrow lock validated: {why}"
    assert "escrow" in why.lower(), why


def test_release_accepts_escrow_lock(st, session):
    """Control: a release over an honest escrow-paying lock validates."""
    _seed_blocks(session)
    good_lock = _stake_lock_tx(to=STAKE_ESCROW, amount=1000)
    _seal(session, good_lock, "0xgoodlock", height=1)
    release = _release_tx("0xgoodlock", auth_nonce="rel-2")
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xrel2", block_version=38, block_height=201)
    assert ok, f"honest release refused: {why}"


def test_bounty_flow_state_ignores_non_escrow_lock(st, session):
    """The v30 outflow bound must sum only escrow-paying locks."""
    from aitbc_chain.protocol_escrow import bounty_flow_state

    good = _bounty_lock_tx(to=BOUNTY_ESCROW, amount=500, nonce="lk-g")
    _seal(session, good, "0xbgood", height=1)
    bad = _bounty_lock_tx(to=USER, amount=400, nonce="lk-b")
    _seal(session, bad, "0xbbad", height=1)
    locked, _outflow, _subs = bounty_flow_state(session, CHAIN, "b-1", only_escrow_locks=True)
    assert locked == 500, f"non-escrow lock counted: locked={locked}, want 500"


def test_pre_v38_non_escrow_lock_replays(st, session):
    """Below the rung the legacy semantics replay byte-identically — a
    non-escrow lock validates and counts, because golden synthetic history
    (and potentially open-island history) carries such rows."""
    tx = _stake_lock_tx(to=USER)
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xlocklegacy", block_version=37, block_height=2)
    assert ok, f"pre-v38 legacy lock refused: {why}"


def test_pre_v38_release_counts_non_escrow_lock(st, session):
    _seed_blocks(session)
    bad_lock = _stake_lock_tx(to=USER, amount=1000)
    _seal(session, bad_lock, "0xlegacylock", height=1)
    release = _release_tx("0xlegacylock", auth_nonce="rel-legacy")
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xrellegacy", block_version=37, block_height=201)
    assert ok, f"pre-v38 legacy release refused: {why}"


def test_bounty_flow_state_pre_v38_counts_all_locks(session):
    from aitbc_chain.protocol_escrow import bounty_flow_state

    good = _bounty_lock_tx(to=BOUNTY_ESCROW, amount=500, nonce="lk-g2")
    _seal(session, good, "0xbgood2", height=1)
    bad = _bounty_lock_tx(to=USER, amount=400, nonce="lk-b2")
    _seal(session, bad, "0xbbad2", height=1)
    locked, _outflow, _subs = bounty_flow_state(session, CHAIN, "b-1", only_escrow_locks=False)
    assert locked == 900, f"pre-rung replay must count every lock: locked={locked}, want 900"
