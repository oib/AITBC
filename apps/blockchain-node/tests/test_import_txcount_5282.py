"""Refs #5282 AUDIT-BN-IMPORT-UNSIGNED-FIELDS-1, leg 1: ``tx_count`` is
covered neither by the block hash nor by any signature, so whoever relays
a block can rewrite it — the importer stored the lie verbatim (3 in an
empty block, -1, 0 in a transfer-bearing block, all accepted) and the
explorer served it. Since v20 the transaction list itself is signed, so
the counted list is the only honest source: a block whose wire count
disagrees with the list it carries is refused. Live-chain gate: zero of
70,737 bc-2 blocks diverge, so no honest catch-up breaks.

Leg 2 (rejected_txs) is deliberately NOT in this pin file — it is a
director-level fork between versioned consensus-format coverage and
hint-semantics that revises #5270, escalated on the row.
"""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

from aitbc_chain.base_models import Account, Block, _to_ait_address
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.sync import ChainSync
from aitbc.crypto.crypto import derive_ethereum_address

CHAIN = "txcount-5282"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
SENDER_KEY = "0x" + "11" * 32
SENDER = derive_ethereum_address(SENDER_KEY)
RECIPIENT = derive_ethereum_address("0x" + "33" * 32)


@pytest.fixture()
def rule_era(monkeypatch):
    """Height-derived rule version at/above v20 — the wire tx_count trust only
    exists in the v20+ era (pre-v20 the importer always counted, so the
    manipulation surface is v20+ only)."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        # base era v8..v50 — structural cap, not an exclusion list: the list
        # shape let v54/v55 re-arm the post-51 era as they landed, and v52's
        # fail-closed header validation then refused the synthetic v20 blocks
        # on the missing state root (#5323). Rungs 51+ add strictness
        # (payload-type storage, fail-closed header fields, rejected-entry
        # revalidation) the synthetic blocks do not carry, and the txcount
        # refusal under test is ungated, so the era does not change what the
        # pins measure. Validator composition note:
        # applied per lane B's own established pattern after the #5293
        # composition interaction (issue comment 159628).
        if 8 <= version <= 50:
            monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)


@pytest.fixture()
def sync_factory(tmp_path, monkeypatch, rule_era):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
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
        session.commit()
    return engine, factory


def _transfer(tx_hash: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "from": SENDER,
        "to": RECIPIENT,
        "amount": 5,
        "fee": 1,
        "nonce": 0,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    body["signature"] = sign_transaction_data(dict(body), SENDER_KEY)
    return body


def _block(tx_count: int, txs: list[dict[str, Any]] | None, height: int = 1) -> dict[str, Any]:
    return {
        "height": height,
        "hash": "0x" + "aa" * 32,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": tx_count,
        "transactions": txs,
        "signature": "0x" + "11" * 65,
    }


def test_p1_empty_block_claiming_three_is_refused(sync_factory):
    """The audit's first manipulation verbatim: tx_count 3 on an empty block."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(_block(3, [], height=1), transactions=[])
    assert result.accepted is False
    assert "tx_count mismatch" in result.reason
    with Session(engine) as session:
        assert (
            session.exec(  # nothing stored — the lie does not reach the db
                __import__("sqlmodel").select(Block).where(Block.chain_id == CHAIN).where(Block.height == 1)
            ).first()
            is None
        )


def test_p2_negative_count_is_refused(sync_factory):
    """The audit's second manipulation: tx_count -1."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(_block(-1, [], height=1), transactions=[])
    assert result.accepted is False
    assert "tx_count mismatch" in result.reason


def test_p3_zero_on_transfer_block_is_refused(sync_factory):
    """The audit's third manipulation: tx_count 0 on a block carrying a transfer."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    tx = _transfer("0x" + "ab" * 32)
    result = sync.import_block(_block(0, [tx], height=1), transactions=[tx])
    assert result.accepted is False
    assert "tx_count mismatch" in result.reason


def _v20_block(tx_count: int, txs: list[dict[str, Any]], height: int = 1) -> dict[str, Any]:
    """A properly-sealed v20-era honest block: the hash covers the transaction
    list, which is exactly why the wire tx_count is redundant."""
    from aitbc_chain.consensus.block_hash import compute_block_hash

    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": T0.isoformat(),
        "tx_count": tx_count,
        "state_root": "",
        "block_metadata": '{"state_transition_version": 20}',
        "signature": "",
        "transactions": txs,
    }
    b["hash"] = compute_block_hash(
        CHAIN, height, b["parent_hash"], b["timestamp"], [t["tx_hash"] for t in txs], b["proposer"], "", "", ""
    )
    return b


def test_p4_honest_counts_accept(sync_factory):
    """Control: an honestly-sealed v20-era block imports exactly as before —
    the counted list and the wire count agree, so honest traffic never trips
    the rule (the live chain carries zero divergent blocks in 70,737)."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    tx = _transfer("0x" + "ab" * 32)
    block = _v20_block(1, [tx], height=1)
    r1 = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert r1.accepted is True, f"honest transfer block must import: {r1.reason}"
    with Session(engine) as session:
        stored = session.exec(
            __import__("sqlmodel").select(Block).where(Block.chain_id == CHAIN).where(Block.height == 1)
        ).one()
    assert stored.tx_count == 1


def test_p5_absent_list_with_claimed_transactions_is_refused(sync_factory):
    """A block claiming transactions it does not carry cannot be applied
    honestly — the absent list counts as empty and the mismatch refuses."""
    engine, factory = sync_factory
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    block = _block(2, None, height=1)
    result = sync.import_block(block, transactions=None)
    assert result.accepted is False
    assert "tx_count mismatch" in result.reason
