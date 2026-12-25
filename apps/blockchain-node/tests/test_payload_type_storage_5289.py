"""#5289 — payload-typed transactions must be stored under their resolved type.

The audit: validation and apply resolve the payload type, but persistence
stores the envelope's outer type. The only-once rules — lock already
released, bounty totals, proposal executed — filter confirmed history by
the stored type, so a payload-typed release sealed as TRANSFER is invisible
to them and the same lock pays out as often as the sender resubmits.

The fix (v51 rung): at/above v47 both persistence pipelines store
`_determine_tx_type` — what the transaction consensus-wise IS. Pre-rung
rows keep the envelope type byte-identically. The mempool same-block guard
resolves payload-aware as node-local policy, no rung needed.

Live-chain gate (read-only, node2 bc-2): zero of 1292 rows carry a stored
type differing from pure resolution — nothing historic depends on the miss.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.mempool_common import _reject_conflicting_stake_release
from aitbc_chain.models import Transaction
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

CHAIN = "pts-5289"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)


@pytest.fixture()
def fixture_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        # v51 armed per-test; everything from v51 up excluded — v52 fail-closed
        # header fields (#5293) and v53 rejected revalidation (#5300) need
        # roots/metadata these pins omit, and any future rung >= 52 inherits
        # v52 semantics through the cascade, so a tuple-exclusion re-breaks
        # with every new rung (#5310 composition note: v54 did exactly that).
        if version >= 8 and version < 51:
            monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
    # v47 deliberately NOT activated here — p1/p3 arm it themselves so the
    # pre-rung control (p2) stays genuinely pre-rung.
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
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


def _signed_tx(tx_hash: str, payload: dict[str, Any] | None = None, nonce: int = 0, value: int = 0) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": ADDR_B,
        "amount": value,
        "value": value,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": payload or {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _sealed_block(tx_count: int, txs: list[dict[str, Any]], height: int, version: int) -> dict[str, Any]:
    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": "0x" + "ab" * 20,
        "timestamp": (T0).isoformat(),
        "tx_count": tx_count,
        "state_root": "",
        "block_metadata": json.dumps({"state_transition_version": version}),
        "signature": "",
        "transactions": txs,
    }
    b["hash"] = compute_block_hash(
        CHAIN, height, b["parent_hash"], b["timestamp"], [t["tx_hash"] for t in txs], b["proposer"], "", "", ""
    )
    return b


def _stored_type(engine, tx_hash: str) -> str | None:
    with Session(engine) as session:
        row = session.exec(select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx_hash)).first()
    return row.type if row is not None else None


def test_p1_payload_typed_tx_stores_resolved_type_at_v51(fixture_db, monkeypatch):
    """The core pin: a MESSAGE tx typed only in its payload must be stored
    as MESSAGE at v51 — pre-fix it lands as the envelope's TRANSFER and every
    type-filtered lookup misses it."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    # raising=False: pre-fix the field does not exist at all — the red must
    # come from the storage assertion (envelope type persisted), not from a
    # harness AttributeError. The rung cascade derives from model_fields, so
    # a pre-fix run simply never reaches v51 — the block then imports at v50
    # and the assertion still measures the envelope storage honestly.
    monkeypatch.setattr(txmeta.settings, "state_transition_v51_height", 1, raising=False)
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "aa" * 32, {"type": "MESSAGE", "message": "hi"})
    block = _sealed_block(1, [tx], 1, 51)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is True, f"block must import: {result.reason}"
    assert _stored_type(engine, tx["tx_hash"]) == "MESSAGE", (
        f"v51 storage must record the resolved type, got {_stored_type(engine, tx['tx_hash'])}"
    )


def test_p2_pre_rung_envelope_storage_preserved(fixture_db):
    """Replay control, green both ways: below v51 the envelope type is
    stored exactly as sealed history carries it."""
    engine, factory = fixture_db
    tx = _signed_tx("0x" + "bb" * 32, {"type": "MESSAGE", "message": "hi"})
    block = _sealed_block(1, [tx], 1, 50)
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    result = sync.import_block(block, transactions=[tx], skip_state_root_validation=True)
    assert result.accepted is True, f"block must import: {result.reason}"
    assert _stored_type(engine, tx["tx_hash"]) == "TRANSFER", (
        f"pre-rung storage must stay envelope-typed, got {_stored_type(engine, tx['tx_hash'])}"
    )


def test_p3_mempool_guard_catches_payload_typed_duplicate(fixture_db):
    """The same-block guard: two payload-typed releases claiming one lock
    conflict — pre-fix neither is even seen as a release."""
    lock = "0x" + "ab" * 32
    first = {"type": "TRANSFER", "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": [lock]}, "tx_hash": "0x" + "01" * 32}
    second = {"type": "TRANSFER", "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": [lock]}, "tx_hash": "0x" + "02" * 32}
    with pytest.raises(ValueError, match="pending release already claims"):
        _reject_conflicting_stake_release(second, [(first["tx_hash"], first)])


def test_p4_mempool_guard_control_unrelated_locks_coexist(fixture_db):
    """Control, green both ways: releases naming disjoint locks never
    conflict."""
    first = {
        "type": "TRANSFER",
        "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": ["0x" + "ab" * 32]},
        "tx_hash": "0x" + "01" * 32,
    }
    second = {
        "type": "TRANSFER",
        "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": ["0x" + "cd" * 32]},
        "tx_hash": "0x" + "02" * 32,
    }
    _reject_conflicting_stake_release(second, [(first["tx_hash"], first)])  # must not raise


def test_p5_only_once_lookup_catches_v47_stored_history(fixture_db):
    """The protective composition: with the first release stored under its
    resolved type (what v51 now produces), a second release claiming the
    same lock is refused at validation — the exact check the envelope-typed
    row invisible to the lookup used to bypass."""
    engine, factory = fixture_db
    lock_hash = "0x" + "ab" * 32
    # the first release, stored as v47 stores it: resolved type, lock named in payload
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + "ff" * 32,
                block_height=1,
                sender=ADDR_A,
                recipient=ADDR_B,
                value=0,
                fee=0,
                nonce=0,
                type="STAKE_RELEASE",
                status="confirmed",
                payload={"type": "STAKE_RELEASE", "lock_tx_hashes": [lock_hash]},
                timestamp=T0,
            )
        )
        session.commit()
    from aitbc_chain.state.state_transition_payload_auth import _claimed_locks_unspent

    with Session(engine) as session:
        ok, msg = _claimed_locks_unspent(session, CHAIN, {lock_hash.lower()}, "0x" + "ee" * 32)
    assert ok is False, f"the honest row must be visible to the only-once lookup: {msg}"
    assert "already released" in msg


def _proposer_ctx_and_host(session, block_version: int):
    """Bind the REAL `_seq_canonical_tx_type` from the proposer pipeline
    against a minimal host — no behavior stubbed: post-v47 the method reads
    only the context and `_determine_tx_type`; the host exists because the
    pre-v51 BRIDGE_LOCK correction consults the tx-root era."""
    import logging
    import types

    from aitbc_chain.consensus.poa import _SeqTxContext
    from aitbc_chain.consensus.poa_tx_pipeline import _TxPipelineMixin

    host = types.SimpleNamespace()
    host._logger = logging.getLogger("pts-5289")
    host._tx_root_era = lambda s, h: False  # tx-root era irrelevant to these pins' types
    bound = types.MethodType(_TxPipelineMixin._seq_canonical_tx_type, host)
    ctx = _SeqTxContext(session, {}, {}, 1, T0, block_version, None)
    return ctx, bound


def test_p6_proposer_side_stores_resolved_type_at_v51(fixture_db):
    """The proposer pipeline is the other persistence path — the audit's
    repro ran through real propose. At v47 it resolves the payload type
    exactly like the importer."""
    engine, factory = fixture_db
    import types

    with factory() as session:
        ctx, bound = _proposer_ctx_and_host(session, 51)
        tx = types.SimpleNamespace(
            content={"type": "TRANSFER", "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": []}},
            tx_hash="0x" + "01" * 32,
        )
        assert bound(ctx, tx) == "STAKE_RELEASE"


def test_p7_proposer_side_pre_rung_envelope_control(fixture_db):
    """Control, green both ways: pre-v51 the proposer keeps the envelope
    type (BRIDGE_LOCK excepted, not exercised here)."""
    engine, factory = fixture_db
    import types

    with factory() as session:
        ctx, bound = _proposer_ctx_and_host(session, 50)
        tx = types.SimpleNamespace(
            content={"type": "TRANSFER", "payload": {"type": "STAKE_RELEASE", "lock_tx_hashes": []}},
            tx_hash="0x" + "01" * 32,
        )
        assert bound(ctx, tx) == "TRANSFER"
