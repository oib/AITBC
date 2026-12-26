"""#5300 — unsigned rejected_txs metadata is a hint that triggers verification,
never evidence.

The audit: entries are sparse and the metadata is outside the signed header
and the block hash, so a relay can inject fabricated entries into served
copies — and the #5070 stranded-stake repair treats any entry as
chain-attested death proof, writing real value down on fabricated evidence.

The fix (v53): import re-validates each entry by the terminal-death
PROPERTY, ignoring the free-text reason — the sender's confirmed nonce in
post-application state has passed the stamped nonce. Verified entries
replicate exactly as before; everything else is stripped from what the node
stores and acts on, so the block row, the rejected rows, the mempool
eviction, and the consumer scan all see only verified deaths.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.base_models import Transaction as ChainTransaction
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.agent_staking import _chain_attested_refusal
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state import side_root_shadow
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height as _ver
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

CHAIN = "rf-5300"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)
ADDR_DEAD = derive_ethereum_address("0x" + "44" * 32)  # nonce already advanced — death reproducible
ADDR_LIVE = derive_ethereum_address("0x" + "55" * 32)  # nonce low — fabrication target


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        # base era v8..v52; v53 is the rung under test, armed per-test. The cap is
        # structural: the exclusion-list shape let v54/v55 silently re-arm the
        # post-53 era and broke every pin here when v55 changed the aux hash (#5323).
        if 8 <= version <= 52:
            monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=ADDR_DEAD, balance=10**9, nonce=5))
        session.add(Account(chain_id=CHAIN, address=ADDR_LIVE, balance=10**9, nonce=1))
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
        session.flush()
        genesis = session.exec(select(Block).where(Block.chain_id == CHAIN, Block.height == 0)).one()
        genesis.state_root = compute_state_root_full(session, CHAIN)
        session.commit()

    def arm53():
        monkeypatch.setattr(txmeta.settings, "state_transition_v53_height", 1, raising=False)

    return engine, factory, arm53


KEY_DEAD = "0x" + "44" * 32
KEY_LIVE = "0x" + "55" * 32


def _transfer(tx_hash: str, nonce: int = 0, key: str = KEY_A, sender: str = ADDR_A) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": sender,
        "to": ADDR_B,
        "amount": 5,
        "value": 5,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, key)
    return tx


def _plant(tx: dict[str, Any]) -> None:
    """Seed the tx into the local mempool — #5307: death verification ties
    sender/nonce to the transaction itself, resolved from the pool. An entry
    about a tx the node does not hold strips fail-closed, so every pin that
    expects a verdict either way must plant first. The conftest hands each
    test a fresh in-memory pool, so nothing leaks across pins."""
    from aitbc_chain.mempool import get_mempool

    get_mempool().add(dict(tx), chain_id=CHAIN, tx_hash=tx["tx_hash"])


def _roots_after_apply(engine, txs: list[dict[str, Any]], height: int = 1) -> tuple[str, str]:
    st = StateTransition()
    with Session(engine) as session:
        for tx in txs:
            data = dict(tx)
            data.setdefault("value", data.get("amount", 0))
            st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=_ver(height), block_height=height
            )
        session.flush()
        root = compute_state_root_full(session, CHAIN)
        aux = side_root_shadow.committed_fingerprint(session.connection().connection, _ver(height))["fingerprint"]
        session.rollback()
    return root, aux


def _entry(sender: str, nonce: int, reason: str, tx_hash: str) -> dict[str, Any]:
    return {"tx_hash": tx_hash, "sender": sender, "nonce": nonce, "type": "TRANSFER", "reason": reason}


def _block(txs, height, state_root, aux, rejected_entries, **overrides):
    metadata = {"state_transition_version": _ver(height), "rejected_txs": rejected_entries}
    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": len(txs),
        "state_root": state_root,
        "aux_state_root": aux,
        "block_metadata": json.dumps(metadata),
        "signature": "",
        "transactions": txs,
    }
    b.update(overrides)
    b["hash"] = compute_block_hash(
        CHAIN,
        height,
        b["parent_hash"],
        str(b["timestamp"]),
        [t["tx_hash"] for t in txs],
        b["proposer"],
        b.get("state_root") or "",
        b.get("bridge_state_root") or "",
        b.get("aux_state_root") or "",
    )
    return b


def _stored_metadata(engine, height: int) -> dict[str, Any]:
    with Session(engine) as session:
        row = session.exec(select(Block).where(Block.chain_id == CHAIN, Block.height == height)).one()
        return json.loads(row.block_metadata)


def _rejected_row(engine, tx_hash: str) -> ChainTransaction | None:
    with Session(engine) as session:
        return session.exec(
            select(ChainTransaction).where(ChainTransaction.chain_id == CHAIN, ChainTransaction.tx_hash == tx_hash)
        ).first()


def test_p1_fabricated_entry_stripped(harness):
    """The audit's attack: an entry naming a live tx whose nonce has NOT
    passed — fabricated by relay or proposer — must replicate as nothing."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "aa" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    victim_hash = "0x" + "fa" * 32
    _plant(_transfer(victim_hash, nonce=1, key=KEY_LIVE, sender=ADDR_LIVE))
    fabricated = _entry(ADDR_LIVE, 5, "nonce_below_confirmed", victim_hash)  # entry CLAIMS nonce 5 — true tx nonce 1 unpassed
    block = _block([tx], 1, root, aux, [fabricated])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True, f"honest block imports; fabrication is stripped, not punished: {result.reason}"
    stored = _stored_metadata(engine, 1)
    assert stored.get("rejected_txs") == [], "fabricated entry must not survive in stored metadata"
    assert _rejected_row(engine, victim_hash) is None, "no death row may be written on fabricated evidence"


def test_p2_honest_nonce_death_replicates(harness):
    """The dominant real death class keeps full power: sender's confirmed
    nonce provably passed the stamped nonce — terminal, reproducible."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "bb" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    dead_hash = "0x" + "dd" * 32
    _plant(_transfer(dead_hash, nonce=2, key=KEY_DEAD, sender=ADDR_DEAD))
    honest = _entry(ADDR_DEAD, 2, "nonce_below_confirmed", dead_hash)  # dead acct nonce is 5 — 2 provably passed
    block = _block([tx], 1, root, aux, [honest])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True, f"{result.reason}"
    stored = _stored_metadata(engine, 1)
    entries = stored.get("rejected_txs") or []
    assert any(e["tx_hash"] == dead_hash for e in entries), "verified death must replicate in stored metadata"
    row = _rejected_row(engine, dead_hash)
    assert row is not None and row.status == "rejected", "verified death must write its rejected row"


@pytest.mark.parametrize(
    "reason",
    ["insufficient balance (has 5, needs 10)", "Stake 2 not found", "nonce_gap_unfilled: expected 4"],
)
def test_p3_nonterminal_death_stripped_even_when_honest(harness, reason):
    """Fail closed per the ruling: deaths without a terminal proof — balance,
    stake-existence, wall-clock gaps — never count, even honestly stamped.
    Stranded stakes for those shapes stay stranded rather than dying on
    fabricated evidence. The nonce matches the account exactly — the entry is
    plausible-looking but carries no terminal proof regardless of its
    free-text reason."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "cc" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    h = "0x" + reason[:2].encode().hex().ljust(64, "0")
    _plant(_transfer(h, nonce=1, key=KEY_LIVE, sender=ADDR_LIVE))
    entry = _entry(ADDR_LIVE, 1, reason, h)
    block = _block([tx], 1, root, aux, [entry])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True
    assert _rejected_row(engine, h) is None, f"{reason!r} must never become death proof"
    stored = _stored_metadata(engine, 1)
    assert stored.get("rejected_txs") == [], f"{reason!r} must be stripped from stored metadata"


def test_p4_consumer_honors_exactly_the_verified_subset(harness):
    """The #5070 death-proof scan reads stored metadata as-is: verified death
    found, fabricated and non-terminal entries invisible — zero consumer-side
    changes, exactly the sanitize-at-store design."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "ee" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    dead_hash = "0x" + "de" * 32
    fabricated_hash = "0x" + "fb" * 32
    _plant(_transfer(dead_hash, nonce=3, key=KEY_DEAD, sender=ADDR_DEAD))
    _plant(_transfer(fabricated_hash, nonce=1, key=KEY_LIVE, sender=ADDR_LIVE))
    entries = [
        _entry(ADDR_DEAD, 3, "nonce_below_confirmed", dead_hash),
        _entry(ADDR_LIVE, 9, "nonce_below_confirmed", fabricated_hash),
    ]
    block = _block([tx], 1, root, aux, entries)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True
    with Session(engine) as session:
        assert _chain_attested_refusal(session, CHAIN, dead_hash) is True, "verified death must be provable"
        assert _chain_attested_refusal(session, CHAIN, fabricated_hash) is False, "fabrication must be invisible"


def test_p5_pre_rung_entries_replicate_unverified(harness):
    """Replay control: pre-v53 the unsigned entries replicate as they always
    have — the fix is forward-looking only."""
    engine, factory, _arm53 = harness  # v53 NOT armed
    tx = _transfer("0x" + "ff" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    entry = _entry(ADDR_LIVE, 9, "anything", "0x" + "99" * 32)
    block = _block([tx], 1, root, aux, [entry])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is True, f"{result.reason}"
    stored = _stored_metadata(engine, 1)
    assert (stored.get("rejected_txs") or []) != [], "pre-rung replication must stay byte-identical"


def test_p6_entry_naming_another_account_stripped(harness):
    """#5307 auditor case 2 — the exact self-stated hole: the entry names
    ADDR_DEAD with nonce 2, a combination whose nonce arithmetic PASSES (dead
    account nonce is 5), but the tx_hash resolves to a live transaction whose
    true sender is ADDR_LIVE. Pre-fix the entry's own fields were believed;
    post-fix the verification reads the transaction and strips."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "aa" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    victim_hash = "0x" + "fc" * 32
    _plant(_transfer(victim_hash, nonce=1, key=KEY_LIVE, sender=ADDR_LIVE))
    forged = _entry(ADDR_DEAD, 2, "nonce_below_confirmed", victim_hash)  # self-stated passing combo, wrong tx
    block = _block([tx], 1, root, aux, [forged])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True, f"{result.reason}"
    assert _stored_metadata(engine, 1).get("rejected_txs") == [], "self-stated sender must not verify"
    assert _rejected_row(engine, victim_hash) is None


def test_p7_true_sender_but_nonce_zero_stripped(harness):
    """#5307 auditor case 3: the entry names the true sender but claims nonce
    0 — passed for the live account (nonce 1) under the old self-stated
    check. The transaction's TRUE nonce is 1, which has not passed, so the
    entry must strip: death proof reads the transaction, not the claim."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "bb" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    victim_hash = "0x" + "fd" * 32
    _plant(_transfer(victim_hash, nonce=1, key=KEY_LIVE, sender=ADDR_LIVE))
    forged = _entry(ADDR_LIVE, 0, "nonce_below_confirmed", victim_hash)  # 0 is passed; true nonce 1 is not
    block = _block([tx], 1, root, aux, [forged])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True
    assert _stored_metadata(engine, 1).get("rejected_txs") == [], "self-stated nonce must not verify"
    assert _rejected_row(engine, victim_hash) is None


def test_p8_nonce_exempt_protocol_write_never_death_proven(harness):
    """#5307 done-when 2: unsigned nonce-exempt protocol writes (the
    STAKE_LOCK top-ups the #5070 consumer actually asks about) have their
    nonce rewritten at apply — no nonce arithmetic can prove them dead, so
    their entries strip even when the account arithmetic would pass. This is
    the consumer's own doctrine enforced at the verification seam."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "cc" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    lock_hash = "0x" + "fe" * 32
    # unsigned protocol write: no signature, placeholder nonce — the shape
    # _tx_slot_key refuses, exactly like a STAKE_LOCK top-up.
    lock_tx = {
        "from": ADDR_DEAD,
        "to": ADDR_B,
        "amount": 3,
        "value": 3,
        "fee": 0,
        "nonce": 0,
        "payload": {"agent_stake_id": "7"},
        "type": "STAKE_LOCK",
        "chain_id": CHAIN,
        "tx_hash": lock_hash,
    }
    _plant(lock_tx)
    entry = _entry(ADDR_DEAD, 0, "nonce_below_confirmed", lock_hash)  # arithmetic would pass: 5 > 0
    block = _block([tx], 1, root, aux, [entry])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True
    assert _stored_metadata(engine, 1).get("rejected_txs") == [], "nonce-exempt writes are never death-proven by a nonce"
    assert _rejected_row(engine, lock_hash) is None


def test_p9_entry_for_tx_not_in_pool_stripped(harness):
    """Fail closed: an entry about a transaction the node does not hold
    cannot be tied to anything — it strips even when its self-stated
    sender/nonce arithmetic passes. The death verdict only ever matters for
    txs the node itself is holding; absence of the tx is absence of proof."""
    engine, factory, arm53 = harness
    arm53()
    tx = _transfer("0x" + "dd" * 32)
    root, aux = _roots_after_apply(engine, [tx])
    ghost_hash = "0x" + "a1" * 32  # never planted
    entry = _entry(ADDR_DEAD, 2, "nonce_below_confirmed", ghost_hash)
    block = _block([tx], 1, root, aux, [entry])
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=False)
    assert result.accepted is True
    assert _stored_metadata(engine, 1).get("rejected_txs") == []
    assert _rejected_row(engine, ghost_hash) is None
