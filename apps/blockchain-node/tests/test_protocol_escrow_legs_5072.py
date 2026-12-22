"""#5072 pins — AUDIT-BN-PROTOCOL-ESCROW-LEGS-CONSENSUS-1.

Consensus validation does not bind the canonical escrow legs of the six
unsigned payload-auth protocol types, so a rogue proposer bypassing
admission entirely (crafting envelopes directly into a self-proposed
block) can drain protocol custody:

- STAKE_RELEASE/STAKE_UNBOND with ``from`` != stake escrow are unsigned
  debits of ANY victim account — the release variant pays the attacker
  the exact-sum of their own matured locks while the victim eats the
  debit (#5031 exact-sum does not help: the sum constraint binds value,
  not custody);
- BOUNTY_LOCK with an escrow sender (the issue's exact pair: crafted
  lock debiting the *stake* escrow, then a payout) launders shared
  custody into the bounty system, where outflows are not
  recipient-bound to lock senders;
- BOUNTY_PAYOUT/BOUNTY_REFUND with ``from`` != bounty escrow likewise
  debit arbitrary victims while satisfying the v30 outflow bound.

Live-chain recon (2026-12-22, bc-2): all 38 stake locks, 14/15 stake
releases (the one exception a ``rejected`` writeback, never sealed), 3/3
unbonds, 31/31 bounty locks, 11/11 payouts, 14/14 refunds carry
canonical legs; zero escrow-sender locks exist. The rung activates
forward-only, dormant by default, so replay is byte-identical regardless.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account, Transaction
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.protocol_escrow import bounty_escrow_address, stake_escrow_address
from aitbc_chain.state.state_transition import StateTransition

CHAIN = "ait-test-5072"
OPERATOR_KEY = keys.PrivateKey(b"\x77" * 32)
OPERATOR = OPERATOR_KEY.public_key.to_checksum_address()
USER_KEY = keys.PrivateKey(b"\x88" * 32)
USER = USER_KEY.public_key.to_checksum_address()
WINNER_KEY = keys.PrivateKey(b"\x99" * 32)
WINNER = WINNER_KEY.public_key.to_checksum_address()
ATTACKER_KEY = keys.PrivateKey(b"\xaa" * 32)
ATTACKER = ATTACKER_KEY.public_key.to_checksum_address()
STAKE_ESCROW = stake_escrow_address()
BOUNTY_ESCROW = bounty_escrow_address()


def _sign(message: dict[str, Any], key: keys.PrivateKey) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _auth(message: dict[str, Any], key: keys.PrivateKey = OPERATOR_KEY) -> dict[str, Any]:
    signer = key.public_key.to_checksum_address()
    return {"signer": signer, "message": message, "signature": _sign(message, key)}


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'legs-5072.db'}", echo=False)
    chain_metadata.create_all(eng)
    return eng


@pytest.fixture
def session(engine):
    s = Session(engine)
    for addr, bal in ((USER, 10**12), (ATTACKER, 10**12), (WINNER, 10**12), (STAKE_ESCROW, 10**12), (BOUNTY_ESCROW, 10**12)):
        s.add(Account(chain_id=CHAIN, address=addr, balance=bal, nonce=0))
    s.commit()
    yield s
    s.close()


@pytest.fixture
def st():
    return StateTransition()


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


def _seed_blocks(session: Session, upto: int = 200) -> None:
    from aitbc_chain.base_models import Block

    for h in range(1, upto + 1):
        session.add(
            Block(chain_id=CHAIN, height=h, hash=f"0x{h:064x}", parent_hash=f"0x{h - 1:064x}", proposer="0x" + "0" * 40)
        )
    session.commit()


def _stake_lock_tx(*, sender: str = USER, to: str = STAKE_ESCROW, amount: int = 1000, nonce: str = "lk-1") -> dict[str, Any]:
    message = {
        "user_address": sender,
        "amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": sender,
        "to": to,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_LOCK",
        "payload": {"auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _bounty_lock_tx(*, sender: str = USER, to: str = BOUNTY_ESCROW, amount: int = 500, nonce: str = "lk-1") -> dict[str, Any]:
    message = {
        "bounty_id": "b-1",
        "user_address": sender,
        "reward_amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": sender,
        "to": to,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "BOUNTY_LOCK",
        "payload": {"bounty_id": "b-1", "auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _release_tx(
    lock_hash: str,
    *,
    sender: str = STAKE_ESCROW,
    recipient: str = USER,
    auth_nonce: str = "rel-1",
    signer_key: keys.PrivateKey = USER_KEY,
) -> dict[str, Any]:
    """Release envelope: the staker signs the unstake message exactly as the
    staking RPC verifies it; legs default to the canonical escrow→staker.
    The auth party-binding keys on the recipient, so crafted-recipient shapes
    sign with whoever claims the payee (a rogue proposer self-signs)."""
    signer = signer_key.public_key.to_checksum_address()
    message = {
        "address": recipient.lower(),
        "stake_id": "s1",
        "amount": 1000,
        "chain_id": CHAIN,
        "action": "unstake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
        "auth_nonce": auth_nonce,
    }
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    sig = signer_key.sign_msg_hash(digest).to_hex()
    return {
        "from": sender,
        "to": recipient,
        "amount": 1000,
        "value": 1000,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_RELEASE",
        "payload": {
            "stake_id": "s1",
            "lock_tx_hashes": [lock_hash],
            "auth": {"signer": signer, "message": message, "signature": sig},
        },
        "chain_id": CHAIN,
    }


def _unbond_tx(*, sender: str = STAKE_ESCROW, recipient: str = STAKE_ESCROW, nonce: str = "ub-1") -> dict[str, Any]:
    message = {
        "agent_stake_id": "as-1",
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": sender,
        "to": recipient,
        "amount": 0,
        "value": 0,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_UNBOND",
        "payload": {"agent_stake_id": "as-1", "auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _payout_tx(
    *, sender: str = BOUNTY_ESCROW, recipient: str = WINNER, amount: int = 400, nonce: str = "po-1"
) -> dict[str, Any]:
    message = {
        "bounty_id": "b-1",
        "submission_id": "sub-1",
        "to": recipient,
        "amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": sender,
        "to": recipient,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "BOUNTY_PAYOUT",
        "payload": {"bounty_id": "b-1", "submission_id": "sub-1", "auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _refund_tx(
    *, sender: str = BOUNTY_ESCROW, recipient: str = USER, amount: int = 400, nonce: str = "rf-1"
) -> dict[str, Any]:
    message = {
        "bounty_id": "b-1",
        "user_address": recipient,
        "amount": amount,
        "auth_nonce": nonce,
        "chain_id": CHAIN,
    }
    return {
        "from": sender,
        "to": recipient,
        "amount": amount,
        "value": amount,
        "fee": 0,
        "nonce": 0,
        "type": "BOUNTY_REFUND",
        "payload": {"bounty_id": "b-1", "auth": _auth(message)},
        "chain_id": CHAIN,
    }


def _seed_matured_lock(
    session: Session, *, sender: str = USER, recipient: str = STAKE_ESCROW, tx_hash: str = "0xgoodlock"
) -> None:
    lock = _stake_lock_tx(sender=sender, to=recipient)
    _seal(session, lock, tx_hash, height=1)


# --- attack pins: wrong-leg envelopes must be refused at v40 ---


def test_release_non_escrow_sender_refused(st, session):
    """The theft shape: a release debiting a victim EOA instead of the
    escrow — exact-sum binds the value, nothing binds the custody."""
    _seed_blocks(session)
    _seed_matured_lock(session)
    release = _release_tx("0xgoodlock", sender=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xr1", block_version=40, block_height=201)
    assert not ok, f"release debiting a non-escrow sender validated: {why}"
    assert "escrow" in why.lower(), why


def test_release_non_escrow_sender_user_refused(st, session):
    """Even the staker themselves may not stand in for the escrow leg."""
    _seed_blocks(session)
    _seed_matured_lock(session)
    release = _release_tx("0xgoodlock", sender=USER)
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xr1b", block_version=40, block_height=201)
    assert not ok, f"release with user sender validated: {why}"


def test_payout_non_escrow_sender_refused(st, session):
    """A payout debiting the attacker satisfies v30 over a real lock —
    the leg binding is the only custody rule."""
    _seed_blocks(session)
    _seal(session, _bounty_lock_tx(), "0xblock", height=1)
    payout = _payout_tx(sender=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, payout, tx_hash="0xp1", block_version=40, block_height=201)
    assert not ok, f"payout debiting a non-escrow sender validated: {why}"
    assert "escrow" in why.lower(), why


def test_refund_non_escrow_sender_refused(st, session):
    _seed_blocks(session)
    _seal(session, _bounty_lock_tx(), "0xblock", height=1)
    refund = _refund_tx(sender=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, refund, tx_hash="0xrf1", block_version=40, block_height=201)
    assert not ok, f"refund debiting a non-escrow sender validated: {why}"
    assert "escrow" in why.lower(), why


def test_unbond_non_escrow_legs_refused(st, session):
    """STAKE_UNBOND with victim legs is an unrestricted unsigned transfer:
    the sequential path never even verifies its auth (shape-only) — the
    leg binding is the entire defense."""
    unbond = _unbond_tx(sender=USER, recipient=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, unbond, tx_hash="0xu1", block_version=40, block_height=2)
    assert not ok, f"unbond with victim legs validated: {why}"
    assert "escrow" in why.lower(), why


def test_unbond_one_way_legs_refused(st, session):
    unbond = _unbond_tx(sender=STAKE_ESCROW, recipient=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, unbond, tx_hash="0xu2", block_version=40, block_height=2)
    assert not ok, f"one-way unbond validated: {why}"


def test_bounty_lock_escrow_sender_refused(st, session):
    """The issue's exact attack: a BOUNTY_LOCK debiting the STAKE escrow —
    v38 passes it (the recipient is right), the laundering completes with
    a payout. The sender must not be protocol custody."""
    lock = _bounty_lock_tx(sender=STAKE_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, lock, tx_hash="0xbl1", block_version=40, block_height=2)
    assert not ok, f"escrow-debiting BOUNTY_LOCK validated: {why}"
    assert "custody" in why.lower() or "escrow" in why.lower(), why


def test_stake_lock_escrow_sender_refused(st, session):
    lock = _stake_lock_tx(sender=BOUNTY_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, lock, tx_hash="0xsl1", block_version=40, block_height=2)
    assert not ok, f"escrow-debiting STAKE_LOCK validated: {why}"


def test_lock_bond_escrow_sender_refused(st, session):
    """The negative set covers all enumerable keyless protocol accounts."""
    from aitbc_chain.state.state_transition_bond import _bond_escrow_ait

    session.add(Account(chain_id=CHAIN, address=_bond_escrow_ait(), balance=10**12, nonce=0))
    session.commit()
    lock = _stake_lock_tx(sender=_bond_escrow_ait())
    ok, why = st.validate_transaction(session, CHAIN, lock, tx_hash="0xsl2", block_version=40, block_height=2)
    assert not ok, f"bond-escrow-debiting lock validated: {why}"


def test_lock_pool_sender_refused(st, session):
    from aitbc_chain.state.liquidity import pool_main_address

    session.add(Account(chain_id=CHAIN, address=pool_main_address(), balance=10**12, nonce=0))
    session.commit()
    lock = _stake_lock_tx(sender=pool_main_address())
    ok, why = st.validate_transaction(session, CHAIN, lock, tx_hash="0xsl3", block_version=40, block_height=2)
    assert not ok, f"pool-debiting lock validated: {why}"


def test_release_to_keyless_refused(st, session):
    """The credit leg must not be protocol custody either: a crafted
    lock pair (escrow→escrow, valid pre-v40 history) must not let a
    release launder value back into custody-shaped accounts."""
    _seed_blocks(session)
    crafted = _stake_lock_tx(sender=BOUNTY_ESCROW, to=STAKE_ESCROW)
    _seal(session, crafted, "0xcraftedlock", height=1)
    release = _release_tx("0xcraftedlock", recipient=BOUNTY_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xr2", block_version=40, block_height=201)
    assert not ok, f"release paying keyless custody validated: {why}"


def test_transfer_envelope_resolved_release_bad_legs_refused(st, session):
    """A TRANSFER envelope resolving to STAKE_RELEASE via payload.type is
    applied under the resolved type — the binding must follow."""
    _seed_blocks(session)
    _seed_matured_lock(session)
    release = _release_tx("0xgoodlock", sender=ATTACKER)
    release["type"] = "TRANSFER"
    release["payload"]["type"] = "STAKE_RELEASE"
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xr3", block_version=40, block_height=201)
    assert not ok, f"TRANSFER-resolved bad-leg release validated: {why}"


# --- controls: canonical shapes must keep validating at v40 ---


def test_honest_lock_passes(st, session):
    tx = _stake_lock_tx()
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xhl1", block_version=40, block_height=2)
    assert ok, f"honest STAKE_LOCK refused at v40: {why}"


def test_honest_bounty_lock_passes(st, session):
    tx = _bounty_lock_tx()
    ok, why = st.validate_transaction(session, CHAIN, tx, tx_hash="0xhl2", block_version=40, block_height=2)
    assert ok, f"honest BOUNTY_LOCK refused at v40: {why}"


def test_honest_release_passes(st, session):
    _seed_blocks(session)
    _seed_matured_lock(session)
    release = _release_tx("0xgoodlock")
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xhr1", block_version=40, block_height=201)
    assert ok, f"honest release refused at v40: {why}"


def test_honest_unbond_passes(st, session):
    unbond = _unbond_tx()
    ok, why = st.validate_transaction(session, CHAIN, unbond, tx_hash="0xhu1", block_version=40, block_height=2)
    assert ok, f"honest unbond refused at v40: {why}"


def test_honest_payout_passes(st, session):
    _seed_blocks(session)
    _seal(session, _bounty_lock_tx(), "0xblock", height=1)
    payout = _payout_tx()
    ok, why = st.validate_transaction(session, CHAIN, payout, tx_hash="0xhp1", block_version=40, block_height=201)
    assert ok, f"honest payout refused at v40: {why}"


def test_honest_refund_passes(st, session):
    _seed_blocks(session)
    _seal(session, _bounty_lock_tx(), "0xblock", height=1)
    refund = _refund_tx()
    ok, why = st.validate_transaction(session, CHAIN, refund, tx_hash="0xhf1", block_version=40, block_height=201)
    assert ok, f"honest refund refused at v40: {why}"


# --- pre-rung replay: legacy permissiveness byte-identical below v40 ---


def test_pre_v40_non_escrow_release_replays(st, session):
    _seed_blocks(session)
    _seed_matured_lock(session)
    release = _release_tx("0xgoodlock", sender=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, release, tx_hash="0xrleg", block_version=39, block_height=201)
    assert ok, f"pre-v40 wrong-leg release refused: {why}"


def test_pre_v40_escrow_sender_lock_replays(st, session):
    lock = _bounty_lock_tx(sender=STAKE_ESCROW)
    ok, why = st.validate_transaction(session, CHAIN, lock, tx_hash="0xblleg", block_version=39, block_height=2)
    assert ok, f"pre-v40 escrow-sender lock refused: {why}"


def test_pre_v40_unbond_wrong_legs_replays(st, session):
    unbond = _unbond_tx(sender=USER, recipient=ATTACKER)
    ok, why = st.validate_transaction(session, CHAIN, unbond, tx_hash="0xuleg", block_version=39, block_height=2)
    assert ok, f"pre-v40 wrong-leg unbond refused: {why}"
