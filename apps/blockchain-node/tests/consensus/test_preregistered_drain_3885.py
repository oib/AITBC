"""MEM-PROPOSAL-RESIDUAL-1 (#3885) — the pre_registered drain is bounded.

``_collect_proposal_txs`` used to hydrate EVERY unsealed ``confirmed``
Transaction row (envelope/payload JSON included) into ``pending_txs`` on
every proposal, bypassing ``max_txs_per_block``/``max_block_size_bytes`` —
a stuck backlog grew the proposal linearly. The drain now orders
oldest-first (``created_at``, ``id``), hydrates at most ``max_txs`` rows,
defers the unused ``envelope`` column, and stops once the remaining byte
budget is spent.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aitbc_chain.base_models import Transaction  # noqa: E402
from aitbc_chain.consensus.poa import PoAProposer  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from sqlmodel import Session, create_engine, select  # noqa: E402

CHAIN = "prereg-drain-fixture"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
SENDER = "0x" + "aa" * 20
RECIPIENT = "0x" + "bb" * 20


class _EmptyMempool:
    """Mempool double: nothing pooled, nothing drained."""

    def pending_tx_hashes(self, chain_id: str) -> set[str]:
        return set()

    def drain(self, max_count: int, max_bytes: int, chain_id: str | None = None) -> list[Any]:
        return []


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(engine)
    return engine


def _proposer(max_txs: int, max_bytes: int) -> PoAProposer:
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(
        chain_id=CHAIN,
        max_txs_per_block=max_txs,
        max_block_size_bytes=max_bytes,
    )
    proposer._logger = MagicMock()
    return proposer


def _seed_preregistered(session: Session, count: int, *, start: int = 0) -> list[str]:
    """Insert ``count`` unsealed confirmed rows, oldest first."""
    hashes: list[str] = []
    for i in range(count):
        tx_hash = f"0x{i + start:064x}"
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash=tx_hash,
                block_height=None,
                sender=SENDER,
                recipient=RECIPIENT,
                payload={"type": "BRIDGE_RELEASE", "i": i},
                envelope={"signed": i},
                created_at=T0 + timedelta(seconds=i),
                nonce=0,
                value=1,
                fee=0,
                type="BRIDGE_RELEASE",
                status="confirmed",
            )
        )
        hashes.append(tx_hash)
    session.commit()
    return hashes


def _collect(proposer: PoAProposer, session: Session):
    return proposer._collect_proposal_txs(session, _EmptyMempool(), block_version=0, mempool_hashes_out=set())


def test_preregistered_drain_capped_and_oldest_first(tmp_path):
    """A backlog larger than max_txs hydrates only the oldest max_txs rows."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        hashes = _seed_preregistered(session, 7)

    proposer = _proposer(max_txs=3, max_bytes=1_000_000)
    with Session(engine) as session:
        pending_txs, _accounts, _existing, _reserved, _stale, _undecodable = _collect(proposer, session)

    # Only the three oldest rows are proposed; selection does not seal them —
    # the apply path stamps block_height later, so all seven stay unsealed.
    assert [tx.tx_hash for tx in pending_txs] == hashes[:3]
    with Session(engine) as session:
        still_unsealed = session.exec(
            select(Transaction.tx_hash).where(
                Transaction.chain_id == CHAIN,
                Transaction.block_height.is_(None),  # type: ignore[union-attr]
                Transaction.status == "confirmed",
            )
        ).all()
    assert sorted(still_unsealed) == sorted(hashes)
    engine.dispose()


def test_preregistered_drain_respects_byte_budget(tmp_path):
    """max_block_size_bytes bounds the appended rows even under the count cap."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        _seed_preregistered(session, 5)

    # Zero byte budget: the mempool drain is empty and no pre-registered row
    # may be appended — the select still runs bounded, the append is refused.
    proposer = _proposer(max_txs=500, max_bytes=0)
    with Session(engine) as session:
        pending_txs, *_ = _collect(proposer, session)
    assert pending_txs == []

    # A budget that fits only the smallest prefix: every appended tx must
    # fit inside it and the total must not exceed it.
    proposer = _proposer(max_txs=500, max_bytes=500)
    with Session(engine) as session:
        pending_txs, *_ = _collect(proposer, session)
    total = sum(getattr(tx, "size_bytes", 0) or 0 for tx in pending_txs)
    assert 0 < len(pending_txs) < 5
    assert total <= 500
    engine.dispose()


def test_preregistered_drain_skips_sealed_and_unconfirmed(tmp_path):
    """Sealed (block_height set) and non-confirmed rows are never candidates."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        hashes = _seed_preregistered(session, 2)
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + "ff" * 32,
                block_height=9,
                sender=SENDER,
                recipient=RECIPIENT,
                payload={},
                created_at=T0,
                nonce=0,
                value=1,
                fee=0,
                type="TRANSFER",
                status="confirmed",
            )
        )
        session.add(
            Transaction(
                chain_id=CHAIN,
                tx_hash="0x" + "ee" * 32,
                block_height=None,
                sender=SENDER,
                recipient=RECIPIENT,
                payload={},
                created_at=T0,
                nonce=0,
                value=1,
                fee=0,
                type="TRANSFER",
                status="pending",
            )
        )
        session.commit()

    proposer = _proposer(max_txs=500, max_bytes=1_000_000)
    with Session(engine) as session:
        pending_txs, *_ = _collect(proposer, session)
    assert sorted(tx.tx_hash for tx in pending_txs) == sorted(hashes)
    engine.dispose()
