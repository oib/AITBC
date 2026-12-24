"""#5018 — PBFT must not produce two certified blocks at one height.

Two faults seen on a four-validator mesh, no dishonest node involved:

* a same-view retry re-emits the FIRST block, but ``propose_and_wait``
  reported success for the caller's fresh one (height 1868);
* validators that had moved on forgot their vote and committed a second block
  at an already decided height for a lagging proposer (height 1885).

Four real engines with real keys exchange signed messages over an in-process bus.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import pytest
import pytest_asyncio
from aitbc_chain.config import settings

from . import test_pbft_view_change_2005 as vc
from .test_locked_cross_author_2171 import _real_body
from .test_pbft_view_change_2005 import KEYS, MEMBERS, _fresh_chain, _proposer  # noqa: F401

pytestmark = pytest.mark.usefixtures("_fresh_chain")

H = 10


class _Bus:
    """Delivers every ``pbft.*`` message to the other nodes; can cut or delay some."""

    def __init__(self) -> None:
        self.nodes: dict[str, Any] = {}
        self.off: set[str] = set()
        self.late: set[str] = set()
        self.held: list[tuple[str, dict[str, Any]]] = []
        self.blocks: list[tuple[str, dict[str, Any]]] = []
        self.commits: list[tuple[int, str, str]] = []
        self.queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    def port(self, me: str) -> Any:
        bus = self

        class _Port:
            async def publish(self, topic: str, payload: dict[str, Any]) -> None:
                if topic.startswith("blocks."):
                    bus.blocks.append((me, copy.deepcopy(payload)))
                    return
                if payload.get("message_type") == "commit":
                    bus.commits.append((payload["sequence_number"], payload["block_hash"], me))
                await bus.queue.put((me, copy.deepcopy(payload)))

        return _Port()

    async def pump(self) -> None:
        while True:
            me, payload = await self.queue.get()
            for addr, node in self.nodes.items():
                if addr == me or addr in self.off or me in self.off:
                    continue
                if addr in self.late or me in self.late:
                    self.held.append((addr, payload))
                    continue
                await node.handle_incoming_message(copy.deepcopy(payload))

    async def release(self) -> None:
        self.late = set()
        held, self.held = self.held, []
        for addr, payload in held:
            await self.nodes[addr].handle_incoming_message(copy.deepcopy(payload))

    def committers(self, height: int, block_hash: str) -> set[str]:
        return {who for seq, h, who in self.commits if seq == height and h == block_hash}


@pytest.fixture
def gates(monkeypatch):
    """The fleet's gate shape: view change on, F3-B and strict certificates unset."""
    for name, value in {
        "pbft_view_change_height": 0,
        "pbft_locked_cross_author_height": 0,
        "pbft_body_hash_check_height": 0,
        "pbft_cross_view_commit_lock_height": None,
        "pbft_certificate_strict_height": None,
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


def _view_of(addr: str, height: int, low: int = 0) -> int:
    return next(v for v in range(low, low + len(MEMBERS)) if _proposer(height, v) == addr)


async def _propose(net: _Bus, who: str, height: int, view: int, tx: str, timeout: float = 1.0, **kw) -> tuple[bool, dict]:
    body = _real_body(who, (tx,), height)
    ok = await net.nodes[who].propose_and_wait(
        who,
        body["hash"],
        timeout=timeout,
        sequence=height,
        view=view,
        block_payload=body if settings.pbft_view_change_height is not None else None,
        **kw,
    )
    await _settle()
    return ok, body


def _seal(net: _Bus, who: list[str], chain: dict[int, str]) -> None:
    """Give ``who`` a sealed chain, the way the proposer wires it."""
    head = max(chain)
    for addr in who:
        net.nodes[addr]._sealed_block_conflict = lambda h, digest: h <= head and chain.get(h) != digest
        net.nodes[addr].sync_to_head(head)


async def _late_retry(net: _Bus, **kw) -> tuple[bool, dict, dict, str]:
    """First round misses quorum because two votes are late; the retry carries a fresh block."""
    who = _proposer(H, 0)
    net.late = set([a for a in MEMBERS if a != who][:2])
    ok, first = await _propose(net, who, H, 0, "0x01", **kw.pop("first", {}))
    assert ok is False
    retry = _real_body(who, ("0x02",), H)
    task = asyncio.create_task(_propose(net, who, H, 0, "0x02", timeout=3.0, **kw.pop("second", {})))
    await asyncio.sleep(0.05)
    await net.release()
    ok, _ = await task
    return ok, first, retry, who


# --- fault 1: votes credited to the wrong block ------------------------------


@pytest.mark.asyncio
async def test_retry_round_is_not_reported_as_success_for_the_new_block(gates, bus):
    ok, first, retry, who = await _late_retry(bus)
    commits = bus.nodes[who].state.committed_messages[f"{H}:0"]
    assert {m.block_hash for m in commits} == {first["hash"]}  # the votes are for the first block
    assert ok is False  # so the caller must not seal the retry
    assert bus.nodes[who].get_certificate(retry["hash"]) == []
    # The decided block still reaches the chain: followers re-seal it.
    assert {b["hash"] for _, b in bus.blocks} == {first["hash"]}


@pytest.mark.asyncio
async def test_retry_with_view_change_off_publishes_the_decided_block(gates, bus):
    """No follower re-seal in this mode, so the proposer must publish what was decided."""
    gates.setattr(settings, "pbft_view_change_height", None)
    who = _proposer(H, 0)
    first_body = _real_body(who, ("0x01",), H)
    ok, first, _retry, who = await _late_retry(
        bus, first={"recovery_body": first_body}, second={"recovery_body": _real_body(who, ("0x02",), H)}
    )
    assert ok is False
    assert [(a, b["hash"], b["transactions"]) for a, b in bus.blocks] == [(who, first["hash"], first["transactions"])]
    certificate = json.loads(bus.blocks[0][1]["block_metadata"])["pbft_certificate"]
    assert len({c["sender"] for c in certificate if c["block_hash"] == first["hash"]}) >= 3


@pytest.mark.asyncio
async def test_plain_round_still_succeeds_for_the_callers_block(gates, bus):
    ok, body = await _propose(bus, _proposer(H, 0), H, 0, "0x01")
    assert ok is True
    assert len(bus.committers(H, body["hash"])) >= 3


@pytest.mark.asyncio
async def test_quorum_wait_ignores_votes_for_another_digest(gates, bus):
    who = _proposer(H, 0)
    node = bus.nodes[who]
    bus.off = set(MEMBERS) - {who}
    other = "0x" + "ee" * 32
    node.state.prepared_messages[f"{H}:0"] = [
        vc.PBFTMessage(
            message_type=vc.PBFTMessageType.PREPARE,
            sender=a,
            view_number=0,
            sequence_number=H,
            digest=node.get_message_digest(other, H, 0),
            signature="",
            timestamp=0.0,
            block_hash=other,
        )
        for a in MEMBERS
        if a != who
    ]
    ok, _ = await _propose(bus, who, H, 0, "0x01", timeout=0.3)
    assert ok is False
    assert not bus.commits


# --- fault 2: a second commit at an old height -------------------------------


async def _decide_two_heights(net: _Bus) -> tuple[str, list[str], dict[int, str], int]:
    """Three validators decide H and H+1 while the fourth is away."""
    away = MEMBERS[0]
    up = [a for a in MEMBERS if a != away]
    net.off = {away}
    chain, last_view = {}, 0
    for height, tx in ((H, "0x01"), (H + 1, "0x11")):
        view = next(v for v in range(4) if _proposer(height, v) != away)
        ok, body = await _propose(net, _proposer(height, view), height, view, tx)
        assert ok is True
        chain[height] = body["hash"]
        if height == H:
            last_view = view
    net.off = set()
    return away, up, chain, last_view


@pytest.mark.parametrize("sealed", ["both", "none", "first"])
@pytest.mark.parametrize("f3b", [None, 0])
@pytest.mark.asyncio
async def test_no_second_commit_at_a_decided_height(gates, bus, sealed, f3b):
    """A lagging proposer offers another block at H. ``none`` is hub's case at
    1885: it had voted on H and H+1 but sealed neither."""
    gates.setattr(settings, "pbft_cross_view_commit_lock_height", f3b)
    for node in bus.nodes.values():
        node.sync_to_head(H - 1)
    away, up, chain, last_view = await _decide_two_heights(bus)
    if sealed != "none":
        _seal(bus, up, chain if sealed == "both" else {H: chain[H]})
    ok, rival = await _propose(bus, away, H, _view_of(away, H, last_view + 1), "0x02")
    assert ok is False
    assert bus.committers(H, chain[H]) >= set(up)
    # The lagging node never voted at H, so its own first commit is legitimate;
    # nobody who committed the decided block may commit the rival.
    assert bus.committers(H, rival["hash"]) <= {away}


@pytest.mark.asyncio
async def test_unsealed_committer_neither_proposes_nor_prepares_a_rival(gates, bus):
    """drill2 heights 2021 and 2040: a node that committed H, holds its commit
    certificate and has not sealed it yet gets the turn at H again. Its floor was
    never raised, so the permit alone would let it vote for its own new block."""
    for node in bus.nodes.values():
        node.sync_to_head(H - 1)
    _away, up, chain, last_view = await _decide_two_heights(bus)
    who = up[0]
    view = _view_of(who, H, last_view + 1)
    ok, rival = await _propose(bus, who, H, view, "0x02", timeout=0.3)
    assert ok is False
    for addr in up:
        state = bus.nodes[addr].state
        assert f"{H}:{view}" not in state.pre_prepare_messages
        votes = [m for ms in state.prepared_messages.values() for m in ms if m.block_hash == rival["hash"]]
        assert votes == []
    assert bus.committers(H, rival["hash"]) == set()


@pytest.mark.asyncio
async def test_unsealed_committer_refuses_a_rival_from_a_lagging_proposer(gates, bus):
    for node in bus.nodes.values():
        node.sync_to_head(H - 1)
    away, up, _chain, last_view = await _decide_two_heights(bus)
    _ok, rival = await _propose(bus, away, H, _view_of(away, H, last_view + 1), "0x02", timeout=0.3)
    voters = {
        m.sender
        for a in MEMBERS
        for ms in bus.nodes[a].state.prepared_messages.values()
        for m in ms
        if m.block_hash == rival["hash"]
    }
    assert not voters & set(up)


@pytest.mark.asyncio
async def test_certified_block_may_still_be_voted_again(gates, bus):
    """The certificate only bars rivals: the decided block stays votable."""
    for node in bus.nodes.values():
        node.sync_to_head(H - 1)
    _away, up, chain, last_view = await _decide_two_heights(bus)
    node = bus.nodes[up[0]]
    assert node._refuse_sealed_rival(H, last_view + 1, chain[H], "prepare") is False
    assert node._refuse_sealed_rival(H, last_view + 1, vc.HB, "prepare") is True


@pytest.mark.asyncio
async def test_sealed_height_still_accepts_votes_for_the_sealed_block(gates, bus):
    """Only a rival is refused; the sealed block itself can still be voted on."""
    who = _proposer(H, 0)
    body = _real_body(who, ("0x01",), H)
    _seal(bus, list(MEMBERS), {H: body["hash"]})
    ok, _ = await _propose(bus, who, H, 0, "0x01")
    assert ok is True


@pytest.mark.asyncio
async def test_sealed_probe_failure_refuses_the_vote(gates, bus):
    who = _proposer(H, 0)

    def broken(_height, _hash):
        raise RuntimeError("database is locked")

    for node in bus.nodes.values():
        node._sealed_block_conflict = broken
    ok, _ = await _propose(bus, who, H, 0, "0x01", timeout=0.3)
    assert ok is False
    assert not bus.commits


@pytest.mark.asyncio
async def test_executing_an_old_height_never_lowers_the_sequence(gates, bus):
    node = bus.nodes[MEMBERS[0]]
    node.state.current_sequence = H + 5
    await node.execute_phase(f"{H}:0")
    assert node.state.current_sequence == H + 5


def test_vote_records_are_kept_until_the_height_is_sealed(gates, _fresh_chain):  # noqa: F811
    consensus = vc._make_consensus()
    consensus.pbft_note_sealed(H - 1)
    assert consensus.pbft_commit_lock_arm(H, vc.HA)
    assert consensus.pbft_vc_prepared_arm(H, 1, vc.HA)
    assert consensus.pbft_commit_lock_arm(H + 1, vc.HB)
    assert consensus.pbft_vc_prepared_arm(H + 1, 0, vc.HB)
    assert consensus.pbft_commit_lock_get(H) == vc.HA
    assert H in consensus.pbft_vc_records()
    # A restart before the seal must not forget either.
    reborn = vc.MultiValidatorPoA(consensus.chain_id)
    assert reborn.pbft_commit_lock_get(H) == vc.HA
    assert H in reborn.pbft_vc_records()
    # Sealed and passed: the next vote drops them.
    reborn.pbft_note_sealed(H + 1)
    assert reborn.pbft_commit_lock_arm(H + 2, vc.HC)
    assert reborn.pbft_vc_prepared_arm(H + 2, 0, vc.HC)
    assert reborn.pbft_commit_lock_get(H) is None
    assert H not in reborn.pbft_vc_records()
    assert reborn.pbft_commit_lock_get(H + 1) == vc.HB  # the tip is kept: it can still be reorged


# --- the proposer wires the real chain into the engine -----------------------


@pytest.fixture
def proposer(monkeypatch, _fresh_chain):  # noqa: F811
    """A real ``PoAProposer`` on a real chain.db sealed up to ``H`` with ``HA``."""
    from aitbc_chain.base_models import Block
    from aitbc_chain.consensus.poa import PoAProposer, ProposerConfig
    from sqlmodel import Session

    addr = MEMBERS[0]
    monkeypatch.setattr(settings, "pbft_consensus_enabled", True)
    monkeypatch.setattr(settings, "validator_keys", json.dumps({addr: KEYS[addr]}))
    monkeypatch.setattr(settings, "validator_set", "")
    db = vc._chain_db(_fresh_chain)
    with Session(db) as session:
        session.add(Block(chain_id=_fresh_chain, height=H, hash=vc.HA, parent_hash=vc.HD, proposer=addr))
        session.commit()
    return PoAProposer(
        config=ProposerConfig(
            chain_id=_fresh_chain, proposer_id=addr, interval_seconds=5, max_block_size_bytes=1_000_000, max_txs_per_block=10
        ),
        session_factory=lambda: Session(db),
        consensus=vc._make_consensus(),
    )


def test_proposer_wires_the_sealed_chain_probe(proposer):
    engine = proposer._pbft_consensus
    assert engine._sealed_height == H
    assert engine.consensus._pbft_sealed_height == H
    assert engine._refuse_sealed_rival(H, 4, vc.HB, "commit") is True
    assert engine._refuse_sealed_rival(H, 4, vc.HA, "commit") is False


def test_sealed_chain_probe_reads_the_local_chain(proposer):
    assert proposer._sealed_block_conflict(H, vc.HB) is True
    assert proposer._sealed_block_conflict(H, vc.HA.upper().replace("0X", "0x")) is False
    assert proposer._sealed_block_conflict(H + 1, vc.HB) is False  # not sealed yet
    assert proposer._sealed_block_conflict(H - 1, vc.HB) is True  # sealed, but no block to compare with
