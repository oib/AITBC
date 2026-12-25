"""#5306 (AUDIT-BN-BRIDGE-CREDIT-FIELDS-MOVED-1, v54): moved-field bridge
credits store canonical payloads — wire form becomes irrelevant.

Since v20 block hashes cover transaction hashes, not contents, and the
credit/refund signature resolves semantic fields payload-first-then-top-
level, a copy of a BRIDGE_REFUND/BRIDGE_RELEASE with fields moved to the
top level is the same logical transaction: valid signature, identical state
roots. But pre-v54 the importer stored the payload verbatim while the
only-once readers (`_refund_lock_record`, `_sealed_release_credit_hash`,
finalizer/confirm/reconcile extraction) read payload-only — a victim node
receiving the moved copy went blind, kept the transfer pending, admitted a
second credit, and split from honest nodes.

The fix canonicalizes at ingestion (the audit's second arm): at/above the
v54 rung the semantic fields are copied into the stored payload when absent
there, payload-first priority matching the signature resolution order. The
delivered form survives verbatim in `envelope`.

Pins, per the row's done-when — "a node with a changed copy: same lookup
result, same transfer status, same answer to a second credit as the other
nodes":

* p1 post-rung both wire forms of one logical refund/release converge to
  the same stored payload through the REAL `_apply_sequential_tx` writer;
* p2 the real dedup readers give the same answer in both universes —
  refund record `refunded` True, release credit hash found — the answer a
  second credit gets;
* p3 pre-rung control: v53 stores verbatim — the moved copy's readers stay
  blind (the audit shape, frozen as the pre-rung consensus truth);
* p4 payload-first priority: a field in both positions keeps the payload
  value, matching signature resolution;
* p5 wiring: both importer write sites route through the canonicalizer.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, select

import aitbc_chain.sync_block_import as sync_import
import aitbc_chain.sync_block_import_sequential as sync_sequential
from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key
from aitbc_chain.base_models import ChainParameter, Transaction
from aitbc_chain.config import settings
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.bridge_credit import sign_bridge_credit
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_escrow import _refund_lock_record, _sealed_release_credit_hash
from aitbc_chain.sync_block_import import BlockImportMixin, _AppendContext

CHAIN = "t5306"
PRE_RUNG = 53
POST_RUNG = 54
HEIGHT = 500


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def authority():
    key = generate_ethereum_private_key()
    return key, derive_ethereum_address(key)


@pytest.fixture(autouse=True)
def _clean_authority_config(monkeypatch):
    monkeypatch.setattr(settings, "bridge_release_authority", "")
    monkeypatch.setattr(settings, "escrow_settlement_authority", "")
    monkeypatch.delenv("BRIDGE_RELEASE_AUTHORITY", raising=False)
    monkeypatch.delenv("ESCROW_RELEASE_ADDRESS", raising=False)
    monkeypatch.delenv("ESCROW_SETTLEMENT_AUTHORITY", raising=False)


def _importer() -> BlockImportMixin:
    obj = object.__new__(BlockImportMixin)
    obj._chain_id = CHAIN
    return obj


def _ctx(session: Session, block_version: int) -> _AppendContext:
    return _AppendContext(
        session=session,
        block_data={"height": HEIGHT},
        block_hash="0x" + "ab" * 32,
        block_version=block_version,
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        tx_only_root=False,
        gate_height=0,
        probe=False,
        reject_tag="",
        check_deadline=lambda: None,
        probe_deadline=None,
        journal=None,
        skip_state_root_validation=True,
    )


def _refund_tx(lock_hash: str = "lock-1") -> dict:
    return {
        "from": "bridge_refund",
        "to": "ait1sender",
        "amount": 55,
        "value": 55,
        "fee": 0,
        "nonce": 0,
        "type": "BRIDGE_REFUND",
        "payload": {
            "type": "BRIDGE_REFUND",
            "transfer_id": "transfer-2",
            "lock_tx_hash": lock_hash,
            "source_chain": "test",
            "target_chain": "ait",
            "amount": 55,
            "asset": "native",
        },
    }


def _release_tx() -> dict:
    return {
        "from": "bridge_release",
        "to": "ait1recipient",
        "amount": 100,
        "value": 100,
        "fee": 0,
        "nonce": 0,
        "type": "BRIDGE_RELEASE",
        "payload": {
            "type": "BRIDGE_RELEASE",
            "transfer_id": "transfer-1",
            "source_chain": "ait",
            "source_sender": "ait1source",
            "target_chain": "test",
            "amount": 100,
            "asset": "native",
            "proof": "proofhash",
        },
    }


def _seed_authority(session: Session, addr: str) -> None:
    """For a known block height the authority resolves from chain history
    alone — env/settings are mempool-only fallbacks. Seed the parameter."""
    session.add(ChainParameter(chain_id=CHAIN, parameter="bridge_release_authority", value=addr, applied_height=1))
    session.commit()


def _sealed_lock(session: Session, lock_hash: str = "lock-1") -> None:
    session.add(
        Transaction(
            chain_id=CHAIN,
            tx_hash=lock_hash,
            sender="ait1sender",
            recipient="bridge_lock",
            payload={"type": "BRIDGE_LOCK", "transfer_id": lock_hash, "target_chain": "ait", "amount": 55, "asset": "native"},
            value=55,
            fee=0,
            nonce=0,
            type="BRIDGE_LOCK",
            block_height=100,
            status="confirmed",
        )
    )
    session.commit()


def _moved_copy(tx: dict) -> dict:
    """The attack wire form: every semantic field lifted out of the payload
    to the top level — same logical transaction to every cryptographic check,
    a different stored payload to a verbatim importer."""
    moved = {k: v for k, v in tx.items() if k != "payload"}
    payload = dict(tx["payload"])
    sig = payload.get("bridge_signature")
    for name in (
        "transfer_id",
        "lock_tx_hash",
        "source_chain",
        "source_sender",
        "target_chain",
        "amount",
        "asset",
        "proof",
        "recipient",
    ):
        if name in payload:
            moved[name] = payload.pop(name)
    payload.pop("type", None)
    if sig is not None:
        payload["bridge_signature"] = sig
    moved["payload"] = payload
    return moved


def _sign(tx: dict, tx_hash: str, key: str) -> dict:
    tx["payload"]["bridge_signature"] = sign_bridge_credit(tx, tx_hash, key)
    return tx


def _import_tx(session: Session, tx_data: dict, tx_hash: str, block_version: int) -> Transaction:
    """Drive the REAL sequential importer write path and return the stored row."""
    tx_data = dict(tx_data)
    tx_data["tx_hash"] = tx_hash
    importer = _importer()
    ctx = _ctx(session, block_version)
    importer._apply_sequential_tx(ctx, tx_data, StateTransition(), None, None, None)
    session.flush()
    row = session.exec(select(Transaction).where(Transaction.tx_hash == tx_hash)).first()
    assert row is not None, "importer wrote no row"
    return row


def _fresh_engine(tmp_path, tag: str):
    eng = create_engine(f"sqlite:///{tmp_path / ('chain-' + tag + '.db')}")
    chain_metadata.create_all(eng)
    return eng


def _stored(engine, tx_data: dict, tx_hash: str, block_version: int, authority_addr: str = "") -> Transaction:
    with Session(engine) as session:
        if authority_addr:
            _seed_authority(session, authority_addr)
        _sealed_lock(session)
        row = _import_tx(session, tx_data, tx_hash, block_version)
        session.commit()
        session.refresh(row)
        payload = dict(row.payload) if isinstance(row.payload, dict) else {}
        envelope = dict(row.envelope) if isinstance(row.envelope, dict) else {}
        row = SimpleNamespace(payload=payload, envelope=envelope, tx_hash=row.tx_hash, status=row.status)
        assert row.status == "confirmed", (
            "the credit must genuinely APPLY — a failed-status row would make "
            "the dedup/second-credit pins vacuous (the audit shape is about "
            "successful credits)"
        )
        return row


# --------------------------------------------------------------------------
# p1: post-rung wire-form convergence through the real writer
# --------------------------------------------------------------------------


def test_p1_moved_and_honest_refund_converge(engine, authority, monkeypatch, tmp_path):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    # one logical transaction = ONE hash: the attack delivers the same credit
    # in different wire forms to different nodes — the signature binds the
    # shared hash and verifies in both forms (the audit's premise).
    honest = _sign(_refund_tx(), "tx-ref-shared", authority[0])
    moved = _moved_copy(honest)
    honest_row = _stored(_fresh_engine(tmp_path, "honest"), honest, "tx-ref-shared", POST_RUNG, addr)
    moved_row = _stored(_fresh_engine(tmp_path, "moved"), moved, "tx-ref-shared", POST_RUNG, addr)
    for field in ("transfer_id", "lock_tx_hash", "source_chain", "target_chain", "asset"):
        assert moved_row.payload.get(field) == honest_row.payload.get(field), field
    assert moved_row.payload.get("lock_tx_hash") == "lock-1"


def test_p1_moved_release_converges(engine, authority, monkeypatch):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    moved = _moved_copy(_sign(_release_tx(), "tx-rel-m", authority[0]))
    row = _stored(engine, moved, "tx-rel-m", POST_RUNG, addr)
    assert row.payload.get("transfer_id") == "transfer-1"
    assert row.payload.get("proof") == "proofhash"


def test_p1_envelope_preserves_delivered_form(engine, authority, monkeypatch):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    moved = _moved_copy(_sign(_refund_tx(), "tx-ref-env", authority[0]))
    row = _stored(engine, moved, "tx-ref-env", POST_RUNG, addr)
    # the original wire shape — fields at top level, absent in payload — is
    # still fully recoverable from the envelope column.
    assert row.envelope.get("lock_tx_hash") == "lock-1"


# --------------------------------------------------------------------------
# p2: the readers — same lookup result, same answer to a second credit
# --------------------------------------------------------------------------


def _seed_and_read(engine, tx: dict, tx_hash: str, version: int, authority_addr: str = "") -> tuple[bool, str | None]:
    with Session(engine) as session:
        if authority_addr:
            _seed_authority(session, authority_addr)
        _sealed_lock(session)
        _import_tx(session, tx, tx_hash, version)
        session.commit()
        record = _refund_lock_record(session, CHAIN, "lock-1")
        release_hash = _sealed_release_credit_hash(session, CHAIN, "transfer-1")
        return record["refunded"], release_hash


def test_p2_second_credit_answer_identical(engine, authority, monkeypatch, tmp_path):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    refund_h = _sign(_refund_tx(), "tx-ref-h2", authority[0])
    refund_m = _moved_copy(_sign(_refund_tx(), "tx-ref-m2", authority[0]))
    honest_answer, _ = _seed_and_read(_fresh_engine(tmp_path, "honest"), refund_h, "tx-ref-h2", POST_RUNG, addr)
    moved_answer, _ = _seed_and_read(_fresh_engine(tmp_path, "moved"), refund_m, "tx-ref-m2", POST_RUNG, addr)
    assert honest_answer is True
    assert moved_answer == honest_answer, "victim node answers a second refund differently — the audit's double-pay"


def test_p2_release_dedup_identical(engine, authority, monkeypatch):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    moved_rel = _moved_copy(_sign(_release_tx(), "tx-rel-m2", authority[0]))
    with Session(engine) as session:
        _seed_authority(session, addr)
        _import_tx(session, moved_rel, "tx-rel-m2", POST_RUNG)
        session.commit()
        found = _sealed_release_credit_hash(session, CHAIN, "transfer-1")
    assert found == "tx-rel-m2", "release invisible to the dedup reader — second release would credit twice"


# --------------------------------------------------------------------------
# p3: pre-rung control — verbatim store, the audit shape frozen
# --------------------------------------------------------------------------


def test_p3_pre_rung_stores_verbatim_and_blind(engine, authority, monkeypatch):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    moved = _moved_copy(_sign(_refund_tx(), "tx-ref-pre", authority[0]))
    row = _stored(engine, moved, "tx-ref-pre", PRE_RUNG, addr)
    assert row.payload.get("lock_tx_hash") is None, "pre-rung must replay byte-identically — verbatim store"
    with Session(engine) as session:
        record = _refund_lock_record(session, CHAIN, "lock-1")
    assert record["refunded"] is False, "pre-rung the moved copy is blind — the audit's documented shape"


# --------------------------------------------------------------------------
# p4: payload-first priority matches signature resolution order
# --------------------------------------------------------------------------


def test_p4_payload_wins_when_present_in_both(engine, authority, monkeypatch):
    _, addr = authority
    monkeypatch.setattr(settings, "bridge_release_authority", addr)
    tx = _sign(_refund_tx(), "tx-ref-both", authority[0])
    tx["lock_tx_hash"] = "lock-TOPLEVEL-WRONG"
    row = _stored(engine, tx, "tx-ref-both", POST_RUNG, addr)
    assert row.payload.get("lock_tx_hash") == "lock-1", (
        "payload-first is the signature resolution order — semantics must not flip"
    )


# --------------------------------------------------------------------------
# p5: wiring — both importer write sites route through the canonicalizer
# --------------------------------------------------------------------------


def test_p5_both_writer_sites_wired():
    seq_src = inspect.getsource(sync_sequential)
    par_src = inspect.getsource(sync_import)
    assert "canonical_import_payload(" in seq_src, "sequential writer bypasses the canonicalizer"
    assert "canonical_import_payload(" in par_src, "parallel writer bypasses the canonicalizer"
    # the call sits in the row construction, rung-gated on the block version
    assert "payload=canonical_import_payload(ctx.block_version" in seq_src
    assert "payload=canonical_import_payload(ctx.block_version" in par_src
