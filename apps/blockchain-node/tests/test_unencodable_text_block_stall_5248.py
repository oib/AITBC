"""AUDIT-BN-UNENCODABLE-TEXT-STOPS-BLOCKS-1 (#5248) — one transaction whose
outer `to`/`type` carries a lone surrogate must not stop block building.

Two layers, mirroring the done-when exactly:

1. **Intake refusal**: text that can't be written as UTF-8 is refused in
   every field of a transaction, on gossip and RPC alike. Pre-fix the outer
   `to`/`type` were never probed — #5164's strictness covers payload fields
   only — so the poison entered the pool freely.
2. **Builder self-cost isolation**: one transaction that can't be read
   costs only itself its place — it leaves the pool with a terminal
   rejection while every honest transaction lands in the block — in BOTH
   mempool modes. Pre-fix the batch account lookup bound the surrogate
   before the proposal try-block: UnicodeEncodeError killed the whole turn,
   and in non-reservation mode the drain had already deleted the honest
   rows with it.

Pin classes:
  defect  — intake refusal + builder isolation; fail pre-fix
  control — legitimate unicode still admitted, clean tx unaffected; pass
            before and after
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, create_engine, select

from aitbc_chain.config import ProposerConfig
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.mempool import DatabaseMempool

CHAIN = "textstall-5248"
SURROGATE = "\ud800"
EMOJI = "ok-🙂-unicode"

_HONEST = {
    "from": "0x" + "aa" * 20,
    "to": "0x" + "bb" * 20,
    "amount": 1,
    "value": 1,
    "fee": 1,
    "nonce": 1,
    "type": "TRANSFER",
    "payload": {},
    "chain_id": CHAIN,
    "signature": "0xsig",
}


def _tx_body(**overrides) -> dict[str, Any]:
    body = dict(_HONEST)
    body.update(overrides)
    return body


def _scan(value):
    """Lazy import — the primitive is post-fix machinery; the file must still
    collect against a pre-fix tree so the split measures honestly."""
    from aitbc_chain.mempool import unencodable_text_path

    return unencodable_text_path(value)


class TestScanPrimitive:
    def test_clean_tx_scans_clean(self):
        assert _scan(_tx_body()) is None

    def test_outer_to_detected(self):
        assert _scan(_tx_body(to=SURROGATE)) == "to"

    def test_outer_type_detected(self):
        assert _scan(_tx_body(type="TRANSFER" + SURROGATE)) == "type"

    def test_nested_payload_detected(self):
        body = _tx_body(payload={"note": {"deep": [SURROGATE]}})
        found = _scan(body)
        assert found is not None and found.startswith("payload")

    def test_legitimate_unicode_passes(self):
        assert _scan(_tx_body(to="0x" + "bb" * 20, payload={"note": EMOJI})) is None


class TestIntakeRefusal:
    """Done-when 1: refused at intake in every field, gossip and RPC. Both
    paths funnel through ``_validate_transaction_admission`` — the pins drive
    it directly with a real in-memory mempool, and the gossip drop-reason
    probe for the gossip-side surface."""

    def _refuses(self, body: dict[str, Any]) -> bool:
        from aitbc_chain.rpc.transactions import _validate_transaction_admission

        class _NullMempool:
            def pending_cost(self, *a, **k):
                return 0

            def get(self, *a, **k):
                return None

        try:
            _validate_transaction_admission(body, _NullMempool())
        except ValueError as exc:
            return "UTF-8 encodable" in str(exc)
        except Exception:
            # any other gate's refusal is not this pin's question — treat as
            # not-the-right-refusal by returning False only when the text
            # refusal is absent; the pins below use bodies clean enough that
            # no other gate fires first for the control.
            raise
        return False

    def test_rpc_intake_refuses_surrogate_to(self):
        with pytest.raises(ValueError, match="UTF-8 encodable"):
            from aitbc_chain.rpc.transactions import _validate_transaction_admission

            _validate_transaction_admission(_tx_body(to=SURROGATE), None)

    def test_rpc_intake_refuses_surrogate_type(self):
        with pytest.raises(ValueError, match="UTF-8 encodable"):
            from aitbc_chain.rpc.transactions import _validate_transaction_admission

            _validate_transaction_admission(_tx_body(type="TRANSFER" + SURROGATE), None)

    def test_intake_refuses_nested_payload_surrogate(self):
        with pytest.raises(ValueError, match="UTF-8 encodable"):
            from aitbc_chain.rpc.transactions import _validate_transaction_admission

            _validate_transaction_admission(_tx_body(payload={"note": {"deep": [SURROGATE]}}), None)

    def test_clean_tx_still_admitted_control(self):
        """Control: the refusal is surgical — a clean signed body raises no
        intake error from the scan. (Deeper gates may still judge it — the
        scan's own verdict is what this pins.)"""
        from aitbc_chain.mempool import unencodable_text_path

        assert unencodable_text_path(_tx_body()) is None

    def test_gossip_drop_reason_refuses_surrogate_to(self):
        """The gossip path: the drop-reason/admission funnel refuses the same
        body — one admission verdict shared by both transports."""
        from aitbc_chain.rpc.transactions import _validate_transaction_admission

        # gossip intake normalizes then validates admission exactly like RPC;
        # the shared funnel is the consensus-relevant surface
        with pytest.raises(ValueError, match="UTF-8 encodable"):
            _validate_transaction_admission(_tx_body(to=SURROGATE), None)


def _make_proposer(db_url: str) -> PoAProposer:
    from aitbc_chain.metadata import chain_metadata

    config = ProposerConfig(
        chain_id=CHAIN,
        proposer_id="test-node",
        interval_seconds=1,
        max_block_size_bytes=1_000_000,
        max_txs_per_block=100,
    )
    engine = create_engine(db_url)
    # the proposal collection reads chain tables (sealed-row duplicate check,
    # account batch fetch) on the same database the pool lives in
    chain_metadata.create_all(engine)
    proposer = PoAProposer(config=config, session_factory=lambda: Session(engine))
    proposer._logger = MagicMock()
    return proposer


def _seed_pool(db_url: str, entries: list[tuple[str, dict[str, Any]]]) -> DatabaseMempool:
    """Direct-insert entries into a database mempool, bypassing admission —
    the only way poison can exist in a pool post-fix (a pre-fix pool, a rogue
    writer, or a row that raced the refusal in)."""
    from aitbc_chain.mempool_common import MempoolEntry

    pool = DatabaseMempool(db_url)
    engine = pool._engine  # noqa: SLF001
    with Session(engine) as session:
        for tx_hash, content in entries:
            stored = json.dumps(content, sort_keys=True, separators=(",", ":"))
            session.add(
                MempoolEntry(
                    chain_id=CHAIN,
                    tx_hash=tx_hash,
                    content=stored,
                    fee=1,
                    size_bytes=len(stored.encode()),
                    received_at=1.0,
                    sender=str(content.get("from") or "").lower() or None,
                    nonce=content.get("nonce"),
                    signed=True,
                )
            )
        session.commit()
    return pool


def _collect(proposer, mempool, *, reservation: bool):
    out: set[str] = set()
    kwargs: dict[str, Any] = {"mempool_hashes_out": out}
    if reservation:
        kwargs.update(
            reservation_owner="test-owner",
            reservation_proposer="0x" + "0" * 40,
            reservation_height=2,
            reservation_round=0,
        )
    result = proposer._collect_proposal_txs(  # noqa: SLF001
        None if proposer._session_factory is None else proposer._session_factory(),
        mempool,
        block_version=2,
        **kwargs,
    )
    # era-tolerant unpack: pre-fix the collect returns a 5-tuple (no isolation
    # class exists); the defect pins fail then because the poison crashes the
    # collection itself, while the controls must pass in both eras.
    pending, account_map, existing, reserved, stale = result[0], result[1], result[2], result[3], result[4]
    undecodable = list(result[5]) if len(result) > 5 else []
    return pending, account_map, existing, reserved, stale, undecodable


class TestBuilderIsolation:
    """Done-when 2: one unreadable transaction costs only itself. The poison
    is seeded directly (admission refuses it post-fix, so it can only ever
    arrive through a rogue writer or a pre-fix pool — the layer-2 defense
    exists for exactly those paths)."""

    def test_reservation_mode_bad_entry_isolated_honest_proceed(self, tmp_path):
        """Defect pin, reservation mode (the live fleet shape): the poisoned
        entry lands in the undecodable list, the honest entries stay pending,
        and nothing raises."""
        db_url = f"sqlite:///{tmp_path}/pool-res.db"
        honest1 = _tx_body(nonce=1)
        honest2 = _tx_body(nonce=2)
        poison = _tx_body(to=SURROGATE, nonce=3)
        pool = _seed_pool(
            db_url,
            [
                ("0x" + "11" * 32, honest1),
                ("0x" + "22" * 32, poison),
                ("0x" + "33" * 32, honest2),
            ],
        )
        proposer = _make_proposer(db_url)
        pending, _accounts, _existing, _reserved, _stale, undecodable = _collect(proposer, pool, reservation=True)
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32], "the poison costs itself its place"
        assert sorted(tx.tx_hash for tx in pending) == ["0x" + "11" * 32, "0x" + "33" * 32], (
            "the honest entries proceed — the turn survives"
        )

    def test_drain_mode_bad_entry_isolated_honest_proceed(self, tmp_path):
        """Defect pin, non-reservation mode: pre-fix the drain deleted the
        honest rows and the crash discarded them — the audit's 'broken to
        deletes the honest transaction too'. Post-fix the isolation happens
        before any crash vector, so the honest entries are in the block."""
        db_url = f"sqlite:///{tmp_path}/pool-drain.db"
        honest = _tx_body(nonce=1)
        poison = _tx_body(to=SURROGATE, nonce=2)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest), ("0x" + "22" * 32, poison)])
        proposer = _make_proposer(db_url)
        pending, _a, _e, _r, _s, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32]
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]

    def test_type_poison_isolated_the_same(self, tmp_path):
        """Defect pin: the audit's second field — a surrogate `type` — takes
        the same isolation path."""
        db_url = f"sqlite:///{tmp_path}/pool-type.db"
        honest = _tx_body(nonce=1)
        poison = _tx_body(type="TRANSFER" + SURROGATE, nonce=2)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest), ("0x" + "22" * 32, poison)])
        proposer = _make_proposer(db_url)
        pending, _a, _e, _r, _s, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in undecodable] == ["0x" + "22" * 32]
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]

    def test_clean_pool_unaffected(self, tmp_path):
        """Control: a clean pool collects exactly as before — zero isolation
        noise on the honest path."""
        db_url = f"sqlite:///{tmp_path}/pool-clean.db"
        honest = _tx_body(nonce=1)
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest)])
        proposer = _make_proposer(db_url)
        pending, _a, _e, _r, _s, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]
        assert undecodable == []

    def test_legitimate_unicode_content_not_isolated(self, tmp_path):
        """Control: legitimate unicode (emoji in a note) is not surrogate
        poison — the scan must not over-block."""
        db_url = f"sqlite:///{tmp_path}/pool-unicode.db"
        honest = _tx_body(nonce=1, payload={"note": EMOJI})
        pool = _seed_pool(db_url, [("0x" + "11" * 32, honest)])
        proposer = _make_proposer(db_url)
        pending, _a, _e, _r, _s, undecodable = _collect(proposer, pool, reservation=False)
        assert [tx.tx_hash for tx in pending] == ["0x" + "11" * 32]
        assert undecodable == []


class TestTerminalRejectionWritable:
    """The undecodable class must be recordable: the rejection row itself
    binds recipient/type — verbatim poison would raise the same encode error
    at the rejection write, losing the terminal outcome and risking the
    commit. The persisted copy carries the lossless replacement form."""

    def test_rejection_row_persists_surrogate_content(self, tmp_path):
        """Defect pin: _persist_rejected_txs writes a terminal rejected row
        for surrogate content without raising, keyed by the true tx_hash."""
        from aitbc_chain.base_models import Transaction
        from aitbc_chain.metadata import chain_metadata

        db_url = f"sqlite:///{tmp_path}/persist.db"
        engine = create_engine(db_url)
        chain_metadata.create_all(engine)
        proposer = _make_proposer(db_url)
        poison = SimpleNamespace(
            tx_hash="0x" + "44" * 32,
            content=_tx_body(to=SURROGATE, nonce=1),
            received_at=1.0,
            fee=1,
            size_bytes=1,
        )
        with Session(engine) as session:
            proposer._persist_rejected_txs(session, [(poison, "undecodable_content")], 2, datetime.now(UTC), commit=True)  # noqa: SLF001
        with Session(engine) as session:
            row = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == "0x" + "44" * 32)
            ).first()
        assert row is not None, "the terminal outcome must persist"
        assert row.status == "rejected"
        assert "undecodable_content" in (row.tx_metadata or "")
        # the stored recipient is the replacement form, not the verbatim poison
        assert row.recipient is not None and SURROGATE not in row.recipient

    def test_clean_rejection_row_unaffected_by_the_lossy_path(self, tmp_path):
        """Control: encodable text passes through the lossy write byte-
        identically — sanitization only ever fires on actual poison."""
        from aitbc_chain.base_models import Transaction
        from aitbc_chain.metadata import chain_metadata

        db_url = f"sqlite:///{tmp_path}/persist-clean.db"
        engine = create_engine(db_url)
        chain_metadata.create_all(engine)
        proposer = _make_proposer(db_url)
        clean = SimpleNamespace(
            tx_hash="0x" + "55" * 32,
            content=_tx_body(nonce=1),
            received_at=1.0,
            fee=1,
            size_bytes=1,
        )
        with Session(engine) as session:
            proposer._persist_rejected_txs(session, [(clean, "nonce_below_confirmed")], 2, datetime.now(UTC), commit=True)  # noqa: SLF001
        with Session(engine) as session:
            row = session.exec(
                select(Transaction).where(Transaction.chain_id == CHAIN, Transaction.tx_hash == "0x" + "55" * 32)
            ).first()
        assert row is not None
        assert row.recipient == _HONEST["to"]
