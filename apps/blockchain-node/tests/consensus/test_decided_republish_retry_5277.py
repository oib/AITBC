"""#5277 — a certificate holder must retry publishing a decided block it never saved.

AUDIT-BC-PBFT-CERT-HOLDER-STALL-1: a validator holding the commit certificate
for a height but not the block keeps the height stuck while the author is down.
The one-shot re-seal (``_maybe_reseal_committed_block``) publishes once at
quorum completion; when that single copy's import fails for a passing reason
the block never lands — there is no retry, although the node holds the body
and the full certificate. The fix re-publishes the decided block when a new
round starts, keeping the rule that a decided height never changes view.

Pins drive only the pre-existing public surface (``sync_view`` round
adoption, gossip publishes) so the pre-fix failure is behavioural, never an
attribute error.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
import pytest_asyncio
from aitbc_chain.config import settings
from aitbc_chain.consensus.pbft import PBFTConsensus, PBFTMessage, PBFTMessageType

from . import test_pbft_view_change_2005 as vc
from .test_locked_cross_author_2171 import _real_body
from .test_pbft_view_change_2005 import KEYS, MEMBERS, Q, _fresh_chain, _proposer  # noqa: F401

pytestmark = pytest.mark.usefixtures("_fresh_chain")

SEQ = 10
VIEW = 0
CID_CHAIN = "atestchain"


@pytest.fixture
def gates(monkeypatch):
    """View change armed at height 0 — the live fleet shape."""
    for name, value in {
        "pbft_view_change_height": 0,
        "pbft_locked_cross_author_height": 0,
        "pbft_body_hash_check_height": 0,
        "pbft_cross_view_commit_lock_height": None,
        "pbft_certificate_strict_height": None,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return monkeypatch


class _FakeGossip:
    def __init__(self) -> None:
        self.published: list[tuple[str, Any]] = []

    async def publish(self, topic: str, payload: Any) -> None:
        self.published.append((topic, payload))


def _block_publishes(gossip: _FakeGossip) -> list[dict[str, Any]]:
    return [p for t, p in gossip.published if t.startswith("blocks.")]


def _engine_with_quorum(proposer: str, local: str, body: dict[str, Any] | None = None) -> tuple[PBFTConsensus, _FakeGossip]:
    """A follower engine holding a completed commit quorum for ``SEQ`` + the body, unsealed."""
    consensus = vc._make_consensus()
    pbft = vc._pbft(consensus, local, KEYS[local])
    gossip = _FakeGossip()
    pbft.set_gossip_backend(gossip)
    body = body if body is not None else _real_body(proposer, ("0xaa01",), SEQ)
    assert consensus.pbft_vc_proposal_store(SEQ, body["hash"], body)
    key = f"{SEQ}:{VIEW}"
    pbft.state.pre_prepare_messages[key] = PBFTMessage(
        message_type=PBFTMessageType.PRE_PREPARE,
        sender=proposer,
        view_number=VIEW,
        sequence_number=SEQ,
        digest=pbft.get_message_digest(body["hash"], SEQ, VIEW),
        signature="",
        timestamp=0.0,
        block_hash=body["hash"],
        block=body,
    )
    pbft.state.committed_messages[key] = [
        PBFTMessage(
            message_type=PBFTMessageType.COMMIT,
            sender=s,
            view_number=VIEW,
            sequence_number=SEQ,
            digest=pbft.get_message_digest(body["hash"], SEQ, VIEW),
            signature="",
            timestamp=0.0,
            block_hash=body["hash"],
        )
        for s in MEMBERS[:Q]
    ]
    return pbft, gossip


async def _drain() -> None:
    for _ in range(20):
        await asyncio.sleep(0.01)


# --- unit pins: the round-adoption retry -----------------------------------


@pytest.mark.asyncio
async def test_round_adoption_republishes_decided_block_when_unsealed(gates):
    """The core liveness pin: cert + body held, block missing locally, author down —
    adopting a new round re-publishes the decided block."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    pbft.sync_to_head(SEQ - 1)  # chain head one below the decided height: block missing
    assert pbft._commit_certificate_known(SEQ)
    pbft.sync_view(1)  # the next round starts
    await _drain()
    (payload,) = _block_publishes(gossip)
    body = _real_body(proposer, ("0xaa01",), SEQ)
    assert payload["hash"] == body["hash"]
    assert payload["height"] == SEQ
    cert = json.loads(payload["block_metadata"])["pbft_certificate"]
    assert len(cert) == Q


@pytest.mark.asyncio
async def test_no_republish_when_height_already_sealed(gates):
    """Self-limiting: once the block is on the local chain the retry stops."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    pbft.sync_to_head(SEQ)  # decided height already sealed locally
    pbft.sync_view(1)
    await _drain()
    assert _block_publishes(gossip) == []


@pytest.mark.asyncio
async def test_no_republish_without_certificate(gates):
    """Commits one short of quorum are not a certificate: nothing decided,
    nothing to re-publish — the retry must not amplify a minority vote."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    key = f"{SEQ}:{VIEW}"
    pbft.state.committed_messages[key] = pbft.state.committed_messages[key][: Q - 1]
    assert not pbft._commit_certificate_known(SEQ)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)
    await _drain()
    assert _block_publishes(gossip) == []


@pytest.mark.asyncio
async def test_no_republish_when_gate_unarmed(gates, monkeypatch):
    """Same dormancy as the re-seal itself: before the view-change gate the
    retry must not exist either."""
    monkeypatch.setattr(settings, "pbft_view_change_height", None)
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)
    await _drain()
    assert _block_publishes(gossip) == []


@pytest.mark.asyncio
async def test_author_does_not_republish_own_block(gates):
    """The author seals through its own proposal path — the re-publishers are
    the OTHER quorum holders, mirroring the re-seal's proposer skip."""
    proposer = _proposer(SEQ, VIEW)
    pbft, gossip = _engine_with_quorum(proposer, proposer)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)
    await _drain()
    assert _block_publishes(gossip) == []


@pytest.mark.asyncio
async def test_no_republish_without_body(gates):
    """Certificate but no persisted body -> nothing to carry (fail closed)."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    consensus = vc._make_consensus()
    pbft = vc._pbft(consensus, local, KEYS[local])
    gossip = _FakeGossip()
    pbft.set_gossip_backend(gossip)
    body = _real_body(proposer, ("0xaa01",), SEQ)
    # quorum + pre-prepare seeded, but the proposal body deliberately never stored
    key = f"{SEQ}:{VIEW}"
    pbft.state.pre_prepare_messages[key] = PBFTMessage(
        message_type=PBFTMessageType.PRE_PREPARE,
        sender=proposer,
        view_number=VIEW,
        sequence_number=SEQ,
        digest=pbft.get_message_digest(body["hash"], SEQ, VIEW),
        signature="",
        timestamp=0.0,
        block_hash=body["hash"],
        block=body,
    )
    pbft.state.committed_messages[key] = [
        PBFTMessage(
            message_type=PBFTMessageType.COMMIT,
            sender=s,
            view_number=VIEW,
            sequence_number=SEQ,
            digest=pbft.get_message_digest(body["hash"], SEQ, VIEW),
            signature="",
            timestamp=0.0,
            block_hash=body["hash"],
        )
        for s in MEMBERS[:Q]
    ]
    assert pbft._commit_certificate_known(SEQ)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)
    await _drain()
    assert _block_publishes(gossip) == []


@pytest.mark.asyncio
async def test_retry_fires_once_per_new_round(gates):
    """Cadence: re-adopting the same view is a no-op, each new round re-fires —
    one fresh copy per round until the import lands."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)
    await _drain()
    assert len(_block_publishes(gossip)) == 1
    pbft.sync_view(1)  # same round again — no re-fire
    await _drain()
    assert len(_block_publishes(gossip)) == 1
    pbft.sync_view(2)  # the next round — a fresh copy
    await _drain()
    assert len(_block_publishes(gossip)) == 2
    pbft.sync_view(1)  # backwards — never
    await _drain()
    assert len(_block_publishes(gossip)) == 2


@pytest.mark.asyncio
async def test_republish_fires_when_sealed_head_never_reported(gates):
    """Unknown local head (no sync_to_head yet) leans towards liveness: a node
    holding cert + body re-publishes rather than staying silent."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    assert pbft._sealed_height is None
    pbft.sync_view(1)
    await _drain()
    assert len(_block_publishes(gossip)) == 1


@pytest.mark.asyncio
async def test_republish_carries_certified_hash_not_rival(gates):
    """A rival pre-prepare at a later view must not divert the re-publish:
    the payload is always the certified block."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    # a rival pre-prepare for the same height in a later view, never certified
    rival = _real_body(proposer, ("0xbb02",), SEQ)
    rkey = f"{SEQ}:{VIEW + 1}"
    pbft.state.pre_prepare_messages[rkey] = PBFTMessage(
        message_type=PBFTMessageType.PRE_PREPARE,
        sender=proposer,
        view_number=VIEW + 1,
        sequence_number=SEQ,
        digest=pbft.get_message_digest(rival["hash"], SEQ, VIEW + 1),
        signature="",
        timestamp=0.0,
        block_hash=rival["hash"],
        block=rival,
    )
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(2)
    await _drain()
    (payload,) = _block_publishes(gossip)
    decided = _real_body(proposer, ("0xaa01",), SEQ)
    assert payload["hash"] == decided["hash"]
    assert payload["hash"] != rival["hash"]


def test_sync_drive_without_event_loop_does_not_raise(gates):
    """Engines driven purely synchronously (no running loop) must not crash on
    round adoption: the retry is skipped, never raised — production always has
    a loop, test drives sometimes do not."""
    proposer = _proposer(SEQ, VIEW)
    local = next(m for m in MEMBERS if m != proposer)
    pbft, gossip = _engine_with_quorum(proposer, local)
    pbft.sync_to_head(SEQ - 1)
    pbft.sync_view(1)  # must not raise
    assert _block_publishes(gossip) == []


# --- integration pins: four engines over an in-process bus ------------------


class _Importer:
    """The node's block-import endpoint model: a delivery either fails inside
    the transient window (the #5276 shape — copies while the window is open do
    not land) or seals the block and reports the head to the engine."""

    def __init__(self) -> None:
        self.failing = False
        self.sealed: dict[int, str] = {}
        self.attempts = 0

    async def deliver(self, engine: PBFTConsensus, payload: dict[str, Any]) -> None:
        self.attempts += 1
        if self.failing:
            return
        height = int(payload["height"])
        self.sealed[height] = str(payload["hash"])
        engine.sync_to_head(height)


class _Net:
    """Delivers pbft votes to the other live nodes and block publishes to every
    live node's importer, the publisher's own copy included — the local loopback
    is what saves the publishing node in production."""

    def __init__(self) -> None:
        self.nodes: dict[str, Any] = {}
        self.importers: dict[str, _Importer] = {}
        self.off: set[str] = set()
        self.queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue()

    def port(self, me: str) -> Any:
        net = self

        class _Port:
            async def publish(self, topic: str, payload: dict[str, Any]) -> None:
                import copy

                await net.queue.put((me, topic, copy.deepcopy(payload)))

        return _Port()

    async def pump(self) -> None:
        import copy

        while True:
            me, topic, payload = await self.queue.get()
            if me in self.off:
                continue  # a down node's publishes never leave it
            if topic.startswith("blocks."):
                for addr, engine in self.nodes.items():
                    if addr in self.off:
                        continue
                    await self.importers[addr].deliver(engine, copy.deepcopy(payload))
                continue
            for addr, engine in self.nodes.items():
                if addr == me or addr in self.off:
                    continue
                await engine.handle_incoming_message(copy.deepcopy(payload))


@pytest_asyncio.fixture
async def net(gates):
    n = _Net()
    for addr in MEMBERS:
        consensus = vc._make_consensus()
        consensus._pbft_safety_persist = lambda: True
        engine = vc._pbft(consensus, addr, KEYS[addr])
        engine._gossip_backend = n.port(addr)
        n.nodes[addr] = engine
        n.importers[addr] = _Importer()
    task = asyncio.create_task(n.pump())
    yield n
    task.cancel()


async def _settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0.01)


async def _run_decided_round(net: _Net, height: int, view: int) -> tuple[str, dict[str, Any]]:
    """A full pre-prepare/prepare/commit round at ``height`` — quorum completes,
    the author's own seal never happens (it is down before its checkpoint)."""
    import copy

    author = _proposer(height, view)
    body = _real_body(author, ("0xaa01",), height)
    for engine in net.nodes.values():
        engine.sync_to_head(height - 1)
    task = asyncio.create_task(
        net.nodes[author].propose_and_wait(
            author,
            body["hash"],
            timeout=2.0,
            sequence=height,
            view=view,
            block_payload=copy.deepcopy(body) if settings.pbft_view_change_height is not None else None,
        )
    )
    await _settle()
    try:
        await asyncio.wait_for(task, timeout=3.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pass
    await _settle()
    return author, body


def _live(net: _Net) -> list[str]:
    return [a for a in MEMBERS if a not in net.off]


@pytest.mark.asyncio
async def test_done_when_cert_holder_recovers_without_restart(net):
    """Done-when pin: one certificate holder whose import fails once, author down —
    the same block ends sealed on the three remaining nodes, no restart."""
    height = SEQ
    author = _proposer(height, 0)
    cert_holder = next(m for m in MEMBERS if m != author)
    net.importers[cert_holder].failing = True  # the transient import failure window
    author, body = await _run_decided_round(net, height, 0)
    # the author dies right after the commit quorum, before its checkpoint
    net.off.add(author)
    # the one-shot re-seal copies arrived inside the failure window; the window now passes
    net.importers[cert_holder].failing = False
    assert height not in net.importers[cert_holder].sealed  # pre-condition: never saved
    # rounds start going by — the live loop's clock-driven sync_view
    for rnd in range(1, 4):
        for addr in _live(net):
            net.nodes[addr].sync_view(rnd)
        await _settle()
    for addr in _live(net):
        assert net.importers[addr].sealed.get(height) == body["hash"], f"{addr} missing the decided block"


@pytest.mark.asyncio
async def test_control_healthy_import_needs_no_retry_and_seals_one_block(net):
    """Control: no import failure — everyone seals from the first re-seal copies,
    no second block at the height ever appears in any publish."""
    height = SEQ
    author, body = await _run_decided_round(net, height, 0)
    net.off.add(author)
    for rnd in range(1, 3):
        for addr in _live(net):
            net.nodes[addr].sync_view(rnd)
        await _settle()
    for addr in _live(net):
        assert net.importers[addr].sealed.get(height) == body["hash"]
    hashes = {h for h in net.importers[addr].sealed.values() for addr in _live(net)}
    assert hashes == {body["hash"]}  # exactly one block ever sealed at the height


@pytest.mark.asyncio
async def test_all_holders_failing_recover_without_restart(net):
    """The audit's strongest row: all three certificate holders miss their one
    import shot — no block in ten rounds pre-fix. Round-driven re-publish
    cures every one of them without a restart."""
    height = SEQ
    author = _proposer(height, 0)
    holders = [m for m in MEMBERS if m != author]
    for m in holders:
        net.importers[m].failing = True
    author, body = await _run_decided_round(net, height, 0)
    net.off.add(author)
    for m in holders:
        net.importers[m].failing = False
        assert height not in net.importers[m].sealed
    for rnd in range(1, 4):
        for addr in _live(net):
            net.nodes[addr].sync_view(rnd)
        await _settle()
    for addr in _live(net):
        assert net.importers[addr].sealed.get(height) == body["hash"], f"{addr} missing the decided block"
