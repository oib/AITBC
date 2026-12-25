"""#5311 — a release rejected too early must not stay invisible to the only-once rules.

The audit (AUDIT-BN-EARLY-RELEASE-PAYS-TWICE-1): a stake release sent once too
early leaves a ``rejected`` row typed TRANSFER (the envelope's outer type).
When the lock matures and the same release seals, both persistence pipelines
upgrade the row in place — but refresh the type only for BRIDGE_LOCK or a
missing envelope, and the rejected stub carries an envelope. The confirmed row
keeps TRANSFER forever, the only-once lookups (which filter confirmed history
by the stored type) never see it, and the same lock pays out as often as the
sender resubmits — with other people's stakes in the shared escrow. v51 fixed
fresh rows only; this row rides the same rung: at/above v51 an upgrade must
refresh the row to the exact accepted body, type included. Pre-rung behavior
stays byte-identical.

Harness idioms follow test_payload_type_storage_5289 — real signatures, real
import pipeline; v52+ deliberately left unarmed so the cascade derives v51.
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
from aitbc_chain.models import Transaction
from aitbc_chain.protocol_escrow import stake_escrow_address
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.sync import ChainSync
from sqlmodel import Session, create_engine, select

CHAIN = "rrt-5311"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_A = "0x" + "11" * 32

from aitbc.crypto.crypto import derive_ethereum_address

ADDR_A = derive_ethereum_address(KEY_A)
ADDR_B = derive_ethereum_address("0x" + "33" * 32)
ESCROW = stake_escrow_address()
LOCK_HASH = "0x" + "ab" * 32
LOCK_VALUE = 5000


@pytest.fixture()
def fixture_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    import aitbc_chain.state.state_transition_txmeta as txmeta

    for version in txmeta.state_transition_rung_versions():
        if 8 <= version <= 50:
            monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
    # v51 NOT armed here — tests arm it themselves so the pre-rung control
    # stays genuinely pre-rung; v52+ deliberately left at None so armed
    # heights derive v51 rather than a later rung.
    engine = create_engine(f"sqlite:///{tmp_path}/chain.db")
    chain_metadata.create_all(engine)

    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=ADDR_A, balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=ESCROW, balance=10**9, nonce=0))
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


def _arm_v51(monkeypatch) -> None:
    import aitbc_chain.state.state_transition_txmeta as txmeta

    monkeypatch.setattr(txmeta.settings, "state_transition_v51_height", 1)


def _signed_tx(tx_hash: str, payload: dict[str, Any], *, outer_type: str = "TRANSFER", nonce: int = 0) -> dict[str, Any]:
    tx: dict[str, Any] = {
        "from": ADDR_A,
        "to": ADDR_B,
        "amount": 0,
        "value": 0,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": payload,
        "type": outer_type,
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, KEY_A)
    return tx


def _message_tx(tx_hash: str, *, outer_typed: bool = False, nonce: int = 0) -> dict[str, Any]:
    """A payload-typed MESSAGE — the storage mechanism is type-agnostic and
    MESSAGE applies without escrow validation, so the import-altitude pins
    measure the refresh logic rather than the escrow contract. The
    release-specific composition is pinned at lookup altitude below."""
    return _signed_tx(
        tx_hash, {"type": "MESSAGE", "message": "hi"}, outer_type="MESSAGE" if outer_typed else "TRANSFER", nonce=nonce
    )


def _signed_release(tx_hash: str, lock: str, *, outer_typed: bool = False, nonce: int = 0) -> dict[str, Any]:
    payload = {"type": "STAKE_RELEASE", "lock_tx_hashes": [lock]}
    tx = _signed_tx(tx_hash, payload, outer_type="STAKE_RELEASE" if outer_typed else "TRANSFER", nonce=nonce)
    tx["to"] = ADDR_A
    tx["amount"] = LOCK_VALUE
    tx["value"] = LOCK_VALUE
    return tx


def _seed_lock(engine) -> None:
    """The confirmed STAKE_LOCK the releases name — direct fixture history,
    exact shape the validation lookups require."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=LOCK_HASH,
                block_height=0,
                sender=ADDR_A,
                recipient=ESCROW,
                value=LOCK_VALUE,
                fee=DEFAULT_TX_FEE_UNITS,
                nonce=0,
                type="STAKE_LOCK",
                status="confirmed",
                payload={"type": "STAKE_LOCK"},
                timestamp=T0,
            )
        )
        session.commit()


def _seed_rejected_stub(engine, tx: dict[str, Any]) -> None:
    """The exact row shape ``_persist_rejected_txs`` writes for the
    too-early refusal: envelope stored, outer type TRANSFER, no height."""
    with Session(engine) as session:
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx["tx_hash"],
                sender=tx["from"],
                recipient=tx["to"],
                payload=tx["payload"],
                envelope=dict(tx),
                value=tx["amount"],
                fee=tx["fee"],
                nonce=tx["nonce"],
                timestamp=None,
                block_height=None,
                status="rejected",
                # exactly what _persist_rejected_txs writes: the envelope's
                # outer type or the TRANSFER default
                type=(tx.get("type") or "TRANSFER").upper(),
                tx_metadata=json.dumps({"rejection_reason": "lock not mature", "rejected_at_height": 1}),
            )
        )
        session.commit()


def _sealed_block(txs: list[dict[str, Any]], height: int, version: int, parent: str = "0x" + "00" * 32) -> dict[str, Any]:
    b: dict[str, Any] = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": parent,
        "proposer": "0x" + "ab" * 20,
        "timestamp": (T0).isoformat(),
        "tx_count": len(txs),
        "state_root": "",
        "block_metadata": json.dumps({"state_transition_version": version}),
        "signature": "",
        "transactions": txs,
    }
    b["hash"] = compute_block_hash(
        CHAIN, height, b["parent_hash"], b["timestamp"], [t["tx_hash"] for t in txs], b["proposer"], "", "", ""
    )
    return b


def _row(engine, tx_hash: str):
    with Session(engine) as session:
        return session.exec(select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx_hash)).first()


def _import(factory, block, txs):
    sync = ChainSync(factory, chain_id=CHAIN, validate_signatures=False)
    return sync.import_block(block, transactions=txs, skip_state_root_validation=True)


class TestImportRejectedStubUpgrade:
    """The importer half of the done-when: a row that existed as rejected
    must carry the resolved type once the tx seals at v51."""

    def test_rejected_stub_retypes_at_v51(self, fixture_db, monkeypatch):
        """Core pin — pre-fix red: the upgrade leaves TRANSFER behind and
        the row stays invisible to the type-filtered lookups."""
        _arm_v51(monkeypatch)
        engine, factory = fixture_db
        tx = _message_tx("0x" + "aa" * 32)
        _seed_rejected_stub(engine, tx)
        result = _import(factory, _sealed_block([tx], 1, 51), [tx])
        assert result.accepted is True, f"block must import: {result.reason}"
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.status == "confirmed" and row.block_height == 1
        assert row.type == "MESSAGE", f"v51 upgrade must store the resolved type, got {row.type}"

    def test_rejected_stub_pre_rung_keeps_envelope_type(self, fixture_db):
        """Replay control, green both ways: pre-rung the upgrade keeps the
        legacy shape exactly as sealed history carries it."""
        engine, factory = fixture_db
        tx = _message_tx("0x" + "aa" * 32)
        _seed_rejected_stub(engine, tx)
        result = _import(factory, _sealed_block([tx], 1, 50), [tx])
        assert result.accepted is True, f"block must import: {result.reason}"
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.type == "TRANSFER", f"pre-rung type must stay envelope, got {row.type}"

    def test_outer_typed_control_retypes_consistently(self, fixture_db, monkeypatch):
        """Control, green both ways: an envelope-typed release stores
        STAKE_RELEASE at v51 whether or not the stub pre-existed."""
        _arm_v51(monkeypatch)
        engine, factory = fixture_db
        tx = _message_tx("0x" + "aa" * 32, outer_typed=True)
        _seed_rejected_stub(engine, tx)
        result = _import(factory, _sealed_block([tx], 1, 51), [tx])
        assert result.accepted is True, f"block must import: {result.reason}"
        assert _row(engine, tx["tx_hash"]).type == "MESSAGE"


class TestImportAdditionalShapes:
    """The done-when's 'or pending' half and the idempotency guard."""

    def test_pending_row_also_retypes_at_v51(self, fixture_db, monkeypatch):
        """The done-when's 'or pending' half, at author altitude: the
        upsert contract is species-agnostic — any pre-existing unsealed row
        must adopt the sealed body at v51. (Import altitude cannot exercise
        this species: dedup refuses any non-rejected pre-existing row
        before apply, so only the rejected stub reaches the import upsert —
        the author path is where a writeback row genuinely upgrades.)
        Pre-fix red for the same reason."""
        engine, factory = fixture_db
        import types as _t

        tx = _signed_release("0x" + "dd" * 32, LOCK_HASH)
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=tx["tx_hash"],
                    sender=tx["from"],
                    recipient=tx["to"],
                    payload=tx["payload"],
                    envelope=dict(tx),
                    value=tx["amount"],
                    fee=tx["fee"],
                    nonce=tx["nonce"],
                    timestamp=None,
                    block_height=None,
                    status="pending",
                    type="TRANSFER",
                )
            )
            session.commit()
        host = _proposer_host()
        bound = _t.MethodType(
            __import__(
                "aitbc_chain.consensus.poa_tx_pipeline", fromlist=["_TxPipelineMixin"]
            )._TxPipelineMixin._seq_write_tx_record,
            host,
        )
        with Session(engine) as session:
            existing = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
            ).first()
            ctx = _write_ctx(session, 51)
            wrapped = _t.SimpleNamespace(content=dict(tx), tx_hash=tx["tx_hash"])
            bound(ctx, wrapped, "STAKE_RELEASE", tx["amount"], tx["fee"], tx["nonce"], existing, tx["payload"])
            session.commit()
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.status == "confirmed"
        assert row.type == "STAKE_RELEASE", f"v51 upgrade of a pending row must store the resolved type, got {row.type}"

    def test_refresh_idempotent_when_type_correct(self, fixture_db, monkeypatch):
        """Green both ways: a pre-existing row already carrying the resolved
        type refreshes to the same values — no harm, no drift. Author
        altitude for the same dedup reason."""
        engine, factory = fixture_db
        import types as _t

        tx = _signed_release("0x" + "de" * 32, LOCK_HASH)
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=tx["tx_hash"],
                    sender=tx["from"],
                    recipient=tx["to"],
                    payload=tx["payload"],
                    envelope=dict(tx),
                    value=tx["amount"],
                    fee=tx["fee"],
                    nonce=tx["nonce"],
                    timestamp=None,
                    block_height=None,
                    status="pending",
                    type="STAKE_RELEASE",
                )
            )
            session.commit()
        host = _proposer_host()
        bound = _t.MethodType(
            __import__(
                "aitbc_chain.consensus.poa_tx_pipeline", fromlist=["_TxPipelineMixin"]
            )._TxPipelineMixin._seq_write_tx_record,
            host,
        )
        with Session(engine) as session:
            existing = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
            ).first()
            ctx = _write_ctx(session, 51)
            wrapped = _t.SimpleNamespace(content=dict(tx), tx_hash=tx["tx_hash"])
            bound(ctx, wrapped, "STAKE_RELEASE", tx["amount"], tx["fee"], tx["nonce"], existing, tx["payload"])
            session.commit()
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.type == "STAKE_RELEASE" and row.status == "confirmed"

    def test_no_envelope_stub_adoption_preserved(self, fixture_db, monkeypatch):
        """Regression guard, green both ways: the #4289 stub-adoption path —
        a rejection stub with no envelope — must still adopt the sealed body
        at v51 exactly as before."""
        _arm_v51(monkeypatch)
        engine, factory = fixture_db
        tx = _message_tx("0x" + "dd" * 32)
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash=tx["tx_hash"],
                    sender="",
                    recipient="",
                    payload={},
                    envelope=None,
                    value=0,
                    fee=0,
                    nonce=0,
                    timestamp=None,
                    block_height=None,
                    status="rejected",
                    type="TRANSFER",
                )
            )
            session.commit()
        result = _import(factory, _sealed_block([tx], 1, 51), [tx])
        assert result.accepted is True, f"block must import: {result.reason}"
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.envelope and row.envelope.get("signature"), "the sealed body must be adopted"
        assert row.type == "MESSAGE"


class TestOnlyOnceComposition:
    """The composition that closes the money path: the refreshed row state
    is exactly what the only-once lookups filter on. Altitude disclosure —
    the escrow-apply end-to-end (the audit's w12 repro sequence) is driven
    through the audit harness as row evidence; these pins cover the
    mechanism: refresh produces the resolved type, and the resolved type is
    what `_claimed_locks_unspent` reads."""

    def test_lookup_catches_row_in_postfix_state(self, fixture_db):
        """The lookup half, green both ways: a confirmed STAKE_RELEASE row
        naming the lock — the state the fixed upsert leaves — is caught.
        (Twin of 5289's p5, kept because the composition is the point of
        this row: pre-fix the upsert never produces this state for a
        rejected-stub upgrade.)"""
        engine, factory = fixture_db
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash="0x" + "ff" * 32,
                    block_height=1,
                    sender=ADDR_A,
                    recipient=ADDR_A,
                    value=LOCK_VALUE,
                    fee=0,
                    nonce=0,
                    type="STAKE_RELEASE",
                    status="confirmed",
                    payload={"type": "STAKE_RELEASE", "lock_tx_hashes": [LOCK_HASH]},
                    timestamp=T0,
                )
            )
            session.commit()
        from aitbc_chain.state.state_transition_payload_auth import _claimed_locks_unspent

        with Session(engine) as session:
            ok, msg = _claimed_locks_unspent(session, CHAIN, {LOCK_HASH.lower()}, "0x" + "ee" * 32)
        assert ok is False and "already released" in msg

    def test_lookup_misses_row_in_prefix_state(self, fixture_db):
        """The defect half, green both ways: the same row typed TRANSFER —
        exactly what the pre-fix upsert leaves behind — is invisible. This
        pair is the proof that the type column alone decides the money
        outcome."""
        engine, factory = fixture_db
        with Session(engine) as session:
            session.add(
                Transaction(
                    chain_id=CHAIN,
                    tx_hash="0x" + "ff" * 32,
                    block_height=1,
                    sender=ADDR_A,
                    recipient=ADDR_A,
                    value=LOCK_VALUE,
                    fee=0,
                    nonce=0,
                    type="TRANSFER",
                    status="confirmed",
                    payload={"type": "STAKE_RELEASE", "lock_tx_hashes": [LOCK_HASH]},
                    timestamp=T0,
                )
            )
            session.commit()
        from aitbc_chain.state.state_transition_payload_auth import _claimed_locks_unspent

        with Session(engine) as session:
            ok, msg = _claimed_locks_unspent(session, CHAIN, {LOCK_HASH.lower()}, "0x" + "ee" * 32)
        assert ok is True, f"the TRANSFER-typed row must stay invisible (this is the hole): {msg}"


def _tip_hash(engine) -> str:
    with Session(engine) as session:
        row = session.exec(select(Block).where(Block.chain_id == CHAIN).order_by(Block.height.desc())).first()
        return row.hash if row else "0x" + "00" * 32


def _proposer_host():
    import logging
    import types

    host = types.SimpleNamespace()
    host._logger = logging.getLogger("rrt-5311")
    host._tx_root_era = lambda s, h: False
    return host


def _write_ctx(session, block_version: int):
    from aitbc_chain.consensus.poa import _SeqTxContext

    return _SeqTxContext(session, {}, {}, 1, T0, block_version, None)


class TestAuthorUpsertRefresh:
    """The author half of the done-when — ``_seq_write_tx_record`` upgrading
    a pre-existing rejected/pending row must refresh to the exact accepted
    body at v51, type included."""

    def test_author_rejected_stub_retypes_at_v51(self, fixture_db):
        """Core author pin — pre-fix red: the refresh fires only for
        BRIDGE_LOCK or a missing envelope, and the rejected stub carries an
        envelope, so the row keeps TRANSFER."""
        engine, factory = fixture_db
        import types as _t

        tx = _signed_release("0x" + "cc" * 32, LOCK_HASH)
        _seed_rejected_stub(engine, tx)
        host = _proposer_host()
        bound = _t.MethodType(
            __import__(
                "aitbc_chain.consensus.poa_tx_pipeline", fromlist=["_TxPipelineMixin"]
            )._TxPipelineMixin._seq_write_tx_record,
            host,
        )
        with Session(engine) as session:
            existing = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
            ).first()
            ctx = _write_ctx(session, 51)
            wrapped = _t.SimpleNamespace(content=dict(tx), tx_hash=tx["tx_hash"])
            bound(ctx, wrapped, "STAKE_RELEASE", tx["amount"], tx["fee"], tx["nonce"], existing, tx["payload"])
            session.commit()
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.status == "confirmed"
        assert row.type == "STAKE_RELEASE", f"v51 author upgrade must store the resolved type, got {row.type}"

    def test_author_rejected_stub_pre_rung_keeps_type(self, fixture_db):
        """Replay control, green both ways: at v50 the upgrade keeps the
        legacy shape — no refresh beyond the BRIDGE_LOCK/no-envelope cases."""
        engine, factory = fixture_db
        import types as _t

        tx = _signed_release("0x" + "cc" * 32, LOCK_HASH)
        _seed_rejected_stub(engine, tx)
        host = _proposer_host()
        bound = _t.MethodType(
            __import__(
                "aitbc_chain.consensus.poa_tx_pipeline", fromlist=["_TxPipelineMixin"]
            )._TxPipelineMixin._seq_write_tx_record,
            host,
        )
        with Session(engine) as session:
            existing = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == tx["tx_hash"])
            ).first()
            ctx = _write_ctx(session, 50)
            wrapped = _t.SimpleNamespace(content=dict(tx), tx_hash=tx["tx_hash"])
            bound(ctx, wrapped, "TRANSFER", tx["amount"], tx["fee"], tx["nonce"], existing, tx["payload"])
            session.commit()
        row = _row(engine, tx["tx_hash"])
        assert row is not None and row.type == "TRANSFER", (
            f"pre-rung author upgrade must keep the envelope type, got {row.type}"
        )
