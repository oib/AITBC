"""ENVELOPE-LOSS-UNSERVABLE-TX-1 (#4289) — confirmed rows must backfill the
signed body when they upgrade a rejection stub.

``_persist_import_rejections`` records apply-rejected txs as stubs
(``payload={}``, ``envelope=NULL``, ``value=0``, ``recipient=''``) because the
importer never had the signed body — the block's ``rejected_txs`` metadata
carries only the hash. When the same tx_hash later seals, every confirm path
must adopt the delivered body: ``_upsert_import_tx_row`` (both import paths),
``_seq_write_tx_record`` and ``_parallel_write_tx_records`` (propose paths).
Before the fix the upgrade stamped only ``block_height``/``status``, leaving a
confirmed row that serves an unsigned payload-empty TRANSFER — peers
bulk-syncing from it hit ``missing_signature`` and wedge (#4288 evidence: 5
live specimens).
"""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402
from aitbc_chain.base_models import Account, Transaction, _to_ait_address  # noqa: E402
from aitbc_chain.consensus.poa import PoAProposer  # noqa: E402
from aitbc_chain.consensus.poa_tx_pipeline import _refresh_row_semantics  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc.utils import sign_transaction_data  # noqa: E402
from aitbc_chain.state.pure_state_transition_base import StateDelta  # noqa: E402
from aitbc_chain.sync import ChainSync  # noqa: E402
from sqlmodel import Session, create_engine, select  # noqa: E402

CHAIN = "envelope-loss-fixture"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_S = "0x" + "11" * 32
SENDER = derive_ethereum_address(KEY_S)
RECIPIENT = "0x" + "bb" * 20
TX_HASH = "0x" + hashlib.sha256(b"envelope-loss-4289").hexdigest()

_TX_DATA: dict[str, Any] = {
    "from": SENDER,
    "to": RECIPIENT,
    "amount": 5,
    "fee": 1,
    "nonce": 0,
    "type": "TRANSFER",
    "payload": {"memo": "backfill-me"},
    "signature": "0x" + "77" * 65,
    "tx_hash": TX_HASH,
    "chain_id": CHAIN,
}


def _signed_content() -> dict[str, Any]:
    content: dict[str, Any] = {
        "from": SENDER,
        "to": RECIPIENT,
        "amount": 5,
        "fee": 1,
        "nonce": 0,
        "type": "TRANSFER",
        "payload": {"memo": "backfill-me"},
        "tx_hash": TX_HASH,
        "chain_id": CHAIN,
    }
    content["signature"] = sign_transaction_data(content, KEY_S)
    return content


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(engine)
    return engine


def _sync() -> ChainSync:
    return ChainSync(lambda: None, chain_id=CHAIN, validate_signatures=False)


def _stub_row(**overrides: Any) -> Transaction:
    """The degenerate row ``_persist_import_rejections`` writes."""
    fields: dict[str, Any] = {
        "chain_id": CHAIN,
        "tx_hash": TX_HASH,
        "sender": SENDER,
        "recipient": "",
        "payload": {},
        "envelope": None,
        "value": 0,
        "fee": 0,
        "nonce": 0,
        "type": "TRANSFER",
        "status": "rejected",
        "block_height": None,
        "tx_metadata": "apply-rejected by proposer 0xprop at height 4: insufficient balance",
    }
    fields.update(overrides)
    return Transaction(**fields)


def _sealed_db_tx(height: int = 9) -> Transaction:
    """The confirmed row the import path builds from the block's tx body."""
    return Transaction(
        chain_id=CHAIN,
        tx_hash=TX_HASH,
        block_height=height,
        sender=_TX_DATA["from"],
        recipient=_TX_DATA["to"],
        payload=dict(_TX_DATA["payload"]),
        envelope=dict(_TX_DATA),
        type="TRANSFER",
        value=_TX_DATA["amount"],
        fee=_TX_DATA["fee"],
        nonce=_TX_DATA["nonce"],
        status="confirmed",
    )


def _fetch_row(session: Session) -> Transaction:
    return session.exec(select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == TX_HASH)).one()


def test_import_confirm_backfills_stub_body(tmp_path):
    """Headline: a rejected stub upgraded by block import must adopt the
    sealed signed body — envelope, payload and semantic columns."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        session.add(_stub_row())
        session.commit()
        sync = _sync()
        sync._upsert_import_tx_row(session, _sealed_db_tx(), tx_only_root=False)
        session.commit()

    with Session(engine) as session:
        row = _fetch_row(session)
        assert row.status == "confirmed"
        assert row.block_height == 9
        assert row.envelope == _TX_DATA
        assert row.envelope["signature"] == _TX_DATA["signature"]
        assert row.payload == {"memo": "backfill-me"}
        assert row.recipient == RECIPIENT
        assert row.value == 5
        assert row.fee == 1
        assert row.type == "TRANSFER"
        # #2745 parity: the dead-letter note must not keep advertising the
        # earlier rejection on a confirmed row.
        assert row.tx_metadata is None
    engine.dispose()


def test_import_upgrade_preserves_row_that_has_envelope(tmp_path):
    """A pending writeback row that already carries a signed envelope is not
    rewritten — only height/status are stamped (pre-#4289 behaviour kept)."""
    engine = _engine(tmp_path)
    stored_envelope = {"signature": "0x" + "99" * 65, "tx_hash": TX_HASH}
    with Session(engine) as session:
        session.add(
            _stub_row(
                status="pending",
                envelope=stored_envelope,
                payload={"job_id": "keep-me"},
                recipient=RECIPIENT,
                value=5,
                fee=1,
                tx_metadata=None,
            )
        )
        session.commit()
        sync = _sync()
        sync._upsert_import_tx_row(session, _sealed_db_tx(), tx_only_root=False)
        session.commit()

    with Session(engine) as session:
        row = _fetch_row(session)
        assert row.status == "confirmed"
        assert row.block_height == 9
        assert row.envelope == stored_envelope
        assert row.payload == {"job_id": "keep-me"}
    engine.dispose()


def _proposer() -> PoAProposer:
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(chain_id=CHAIN)
    proposer._logger = MagicMock()
    return proposer


def _pending_tx(signed: bool = False, **content_overrides: Any) -> SimpleNamespace:
    content: dict[str, Any] = (
        _signed_content()
        if signed
        else {
            "from": SENDER,
            "to": RECIPIENT,
            "amount": 5,
            "fee": 1,
            "nonce": 0,
            "type": "TRANSFER",
            "payload": {"memo": "backfill-me"},
            "signature": "0xsig",
            "tx_hash": TX_HASH,
            "chain_id": CHAIN,
        }
    )
    content.update(content_overrides)
    return SimpleNamespace(tx_hash=TX_HASH, content=content, received_at=0.0, fee=1, size_bytes=1)


def test_sequential_propose_confirm_backfills_stub(tmp_path):
    """Propose-side confirm of an import stub: the sealed row must carry the
    delivered payload + envelope, not the stub's empty columns."""
    engine = _engine(tmp_path)
    canonical_sender = _to_ait_address(SENDER)
    canonical_recipient = _to_ait_address(RECIPIENT)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=canonical_sender, balance=10_000, nonce=0))
        session.add(Account(chain_id=CHAIN, address=canonical_recipient, balance=0, nonce=0))
        session.add(_stub_row())
        session.commit()

    proposer = _proposer()
    rejected: list[tuple[Any, str]] = []
    signed = _signed_content()
    with Session(engine) as session:
        account = session.get(Account, (CHAIN, canonical_sender))
        processed, _changed, ok = proposer._process_txs_sequential(
            session,
            [_pending_tx(signed=True)],
            {canonical_sender: account},
            {},
            next_height=2,
            timestamp=T0,
            rejected=rejected,
        )
        assert ok is True
        assert processed, f"tx must seal over the stub: rejected={rejected}"
        session.commit()

    with Session(engine) as session:
        row = _fetch_row(session)
        assert row.status == "confirmed"
        assert row.block_height == 2
        assert row.tx_metadata is None
        assert row.envelope is not None and row.envelope.get("signature") == signed["signature"]
        assert row.payload == {"memo": "backfill-me"}
        assert row.recipient == RECIPIENT
        assert row.value == 5
        assert row.fee == 1
    engine.dispose()


def _parallel_write(proposer: PoAProposer, session: Session, tx: SimpleNamespace, tx_hash: str):
    delta = StateDelta(
        sender=tx.content["from"],
        recipient=tx.content["to"],
        sender_balance_change=-5,
        recipient_balance_change=5,
        sender_nonce_change=1,
        success=True,
        tx_type="TRANSFER",
        tx_hash=tx_hash,
    )
    unsealed = proposer._parallel_unsealed_tx_rows(session, [(0, delta, tx)], CHAIN)
    return proposer._parallel_write_tx_records(
        session,
        [(0, delta, tx)],
        unsealed,
        {tx_hash: {"nonce": 0}},
        CHAIN,
        7,
        T0,
        {},
    )


def test_parallel_propose_confirm_upgrades_stub(tmp_path):
    """Parallel propose path: the unsealed-row lookup must FIND the rejected
    stub (pre-fix it queried status='confirmed' only) and the write must
    backfill the body — before the fix the insert collided on
    (chain_id, tx_hash)."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        session.add(_stub_row())
        session.commit()

    proposer = _proposer()
    tx = _pending_tx()
    with Session(engine) as session:
        processed, _changed = _parallel_write(proposer, session, tx, TX_HASH)
        session.commit()
        assert [t.tx_hash for t in processed] == [TX_HASH]

    with Session(engine) as session:
        rows = session.exec(select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == TX_HASH)).all()
        assert len(rows) == 1, "stub must be upgraded in place, not duplicated"
        row = rows[0]
        assert row.status == "confirmed"
        assert row.block_height == 7
        assert row.tx_metadata is None
        assert row.envelope is not None and row.envelope.get("signature") == "0xsig"
        assert row.payload == {"memo": "backfill-me"}
        assert row.recipient == RECIPIENT
        assert row.value == 5
        assert row.fee == 1
    engine.dispose()


def test_parallel_unsealed_lookup_finds_rejected_stub(tmp_path):
    """Direct pin on the lookup: rejected stubs are unsealed rows and must be
    returned so the write path upgrades instead of inserting."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        session.add(_stub_row())
        session.commit()
        proposer = _proposer()
        delta = StateDelta(
            sender=SENDER,
            recipient=RECIPIENT,
            sender_balance_change=-5,
            recipient_balance_change=5,
            sender_nonce_change=1,
            success=True,
            tx_type="TRANSFER",
            tx_hash=TX_HASH,
        )
        tx = _pending_tx()
        found = proposer._parallel_unsealed_tx_rows(session, [(0, delta, tx)], CHAIN)
        assert TX_HASH in found
        assert found[TX_HASH].status == "rejected"
    engine.dispose()


def test_refresh_row_semantics_covers_stub_shape():
    """Unit pin for the shared refresh helper against the exact stub column
    shape (empty recipient, zero value/fee, empty payload, no envelope)."""
    record = _stub_row()
    _refresh_row_semantics(record, dict(_TX_DATA), "TRANSFER", 5, 1, 0)
    assert record.sender == SENDER
    assert record.recipient == RECIPIENT
    assert record.value == 5
    assert record.fee == 1
    assert record.nonce == 0
    assert record.type == "TRANSFER"
    assert record.payload == {"memo": "backfill-me"}
    assert record.envelope == _TX_DATA
