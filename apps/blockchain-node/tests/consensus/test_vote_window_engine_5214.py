"""#5214 — the vote-evidence window must prune on a running node, counted from
the stored chain head.

Pre-fix the floor counted from ``_pbft_sequence``, which nothing ever
advances (dead since f3069a3a7, #2409): the floor stayed negative forever and
no vote was ever dropped — the exact table the audit measured on four real
engines at 10/40/90 decided blocks. The #3848 suite passed because it set
the counter by hand. These pins let real engines decide consecutive heights
over an in-process bus, persist the decided blocks the way the node does,
and never touch the counter.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from aitbc_chain.config import settings
from aitbc_chain.database import session_scope
from aitbc_chain.models import Block

from . import test_pbft_view_change_2005 as vc
from .test_locked_cross_author_2171 import _real_body
from .test_pbft_view_change_2005 import KEYS, MEMBERS, _fresh_chain, _proposer  # noqa: F401

pytestmark = pytest.mark.usefixtures("_fresh_chain")

WINDOW = 4
HEIGHTS = 9  # decide heights 1..9 — with window 4 the floor lands at 5


class _Bus:
    """Delivers every pbft message to the other nodes — the 5018 shape, minus the faults."""

    def __init__(self) -> None:
        self.nodes: dict[str, object] = {}
        self.queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()

    def port(self, me: str):
        bus = self

        class _Port:
            async def publish(self, topic: str, payload: dict) -> None:
                await bus.queue.put((me, copy.deepcopy(payload)))

        return _Port()

    async def pump(self) -> None:
        while True:
            me, payload = await self.queue.get()
            for addr, node in self.nodes.items():
                if addr == me:
                    continue
                await node.handle_incoming_message(copy.deepcopy(payload))


@pytest.fixture
def gates(monkeypatch):
    for name, value in {
        "pbft_view_change_height": 0,
        "pbft_locked_cross_author_height": 0,
        "pbft_body_hash_check_height": 0,
        "pbft_cross_view_commit_lock_height": None,
        "pbft_certificate_strict_height": None,
        "pbft_vote_evidence_window_blocks": WINDOW,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return monkeypatch


@pytest_asyncio.fixture
async def bus():
    net = _Bus()
    for addr in MEMBERS:
        consensus = vc._make_consensus()
        # The nodes share one test chain dir; each must keep its own vote state.
        consensus._pbft_safety_persist = lambda: True
        engine = vc._pbft(consensus, addr, KEYS[addr])
        engine._gossip_backend = net.port(addr)
        net.nodes[addr] = engine
    task = asyncio.create_task(net.pump())
    yield net
    task.cancel()


async def _settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0.01)


def _seal(chain_id: str, height: int, block_hash: str, proposer: str) -> None:
    """Persist the decided block — exactly what the node does after a decision."""
    now = datetime.now(UTC)
    with session_scope(chain_id) as session:
        session.add(
            Block(
                chain_id=chain_id,
                height=height,
                hash=block_hash,
                parent_hash=f"0x{height - 1:064x}",
                proposer=proposer,
                timestamp=now,
                tx_count=0,
            )
        )
        session.commit()


def _vote_sequences(consensus) -> set[int]:
    seqs: set[int] = set()
    for store in (consensus.prepare_messages, consensus.commit_messages):
        for records in store.values():
            seqs.update(r.get("sequence_number") for r in records if r.get("sequence_number") is not None)
    return seqs


@pytest.mark.asyncio
async def test_window_prunes_from_the_stored_chain_head(gates, bus):
    """The audit's measurement, inverted: the counter never moves, yet the
    stores stop growing once the head passes the window."""
    chain_id = vc._CID
    decided: dict[int, str] = {}
    for height in range(1, HEIGHTS + 1):
        who = _proposer(height, 0)
        body = _real_body(who, (f"0x{height:02x}",), height)
        ok = await bus.nodes[who].propose_and_wait(
            who,
            body["hash"],
            timeout=3.0,
            sequence=height,
            view=0,
            block_payload=body if settings.pbft_view_change_height is not None else None,
        )
        await _settle()
        assert ok is True, f"height {height} must decide"
        _seal(chain_id, height, body["hash"], who)
        decided[height] = body["hash"]

    node = bus.nodes[_proposer(HEIGHTS, 0)]
    consensus = node.consensus

    # the audit's central fact: the counter is never advanced on a running node
    assert consensus._pbft_sequence == 0

    # yet the window prunes. Pruning happens on record, and the last votes of
    # the run were recorded while the sealed head was still 8 — floor 4.
    # Heights 1..3 are below every possible floor of the run and must be gone.
    seqs = _vote_sequences(consensus)
    assert seqs, "the engines must have recorded real votes"
    assert min(seqs) >= (HEIGHTS - 1) - WINDOW, f"votes below the floor survived: {sorted(seqs)}"
    assert not [s for s in (1, 2, 3) if s in seqs], f"the deep history must be pruned: {sorted(seqs)}"
    assert max(seqs) >= HEIGHTS - 1, "recent votes must be present"


@pytest.mark.asyncio
async def test_without_the_fix_the_list_would_hold_every_height(gates, bus):
    """Shape control: with the window disabled the same run keeps every vote —
    proving the prune above is the window's work, not the harness dropping votes."""
    gates.setattr(settings, "pbft_vote_evidence_window_blocks", 0)
    chain_id = vc._CID
    for height in range(1, 5):
        who = _proposer(height, 0)
        body = _real_body(who, (f"0x{height:02x}",), height)
        ok = await bus.nodes[who].propose_and_wait(
            who,
            body["hash"],
            timeout=3.0,
            sequence=height,
            view=0,
            block_payload=body if settings.pbft_view_change_height is not None else None,
        )
        await _settle()
        assert ok is True
        _seal(chain_id, height, body["hash"], who)

    consensus = bus.nodes[_proposer(4, 0)].consensus
    seqs = _vote_sequences(consensus)
    assert 1 in seqs, "with the window disabled even the oldest votes stay — the harness itself never drops them"
