"""#5021: a rate-limited bulk pull must not quarantine the ahead peer, and the
node must not then propose on its stale head.

drill2 n1, 22 Dec 13:25 UTC (scenarios/evidence/5000/full-n1-journal.log):
peer ahead at 1886 vs local 1884 → freshness gate kicked a pull → the node's
OWN bulk-sync rate limiter skipped the pull inside bulk_import_from → the
pull "finished" instantly having done nothing → the reconcile saw the head
unmoved and quarantined the peer for 600s → both ahead peers quarantined
within 10 seconds → "Every ahead peer is quarantined — proposing on local
head" → the height-1885 split of #5018. The peers did nothing wrong: they
never even got to serve a block.

The fix: the rate-limit skip is recorded per source inside ChainSync, the
sync manager exposes it, and the reconcile spares a peer whose most recent
pull never ran — the peer stays in the ahead check, so the verdict remains
STALE and the proposal stays blocked until a real pull lands. Genuinely
useless peers (pull ran, head unmoved) still quarantine — the escape hatch
is preserved for them alone.
"""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aitbc_chain.config import ProposerConfig, settings
from aitbc_chain.consensus.poa import PoAProposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.metrics import metrics_registry
from aitbc_chain.models import Block
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_manager import ChainSyncState, SyncManager
from sqlmodel import Session, create_engine

CHAIN = "test-chain"
PEER = "https://a.example"


@pytest.fixture(autouse=True)
def _default_chain_is_test_chain(monkeypatch):
    monkeypatch.setattr(settings, "chain_id", "test-chain")


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics_registry.reset()
    yield
    metrics_registry.reset()


# ---------------------------------------------------------------------------
# freshness-gate harness (mirrors test_proposal_freshness.py)
# ---------------------------------------------------------------------------


def _proposer(sync_manager=None) -> PoAProposer:
    config = ProposerConfig(
        chain_id="test-chain",
        proposer_id="test-proposer",
        interval_seconds=1.0,
        max_txs_per_block=10,
        max_block_size_bytes=1_000_000,
    )
    return PoAProposer(
        config=config,
        session_factory=lambda: Mock(),
        sync_manager=sync_manager if sync_manager is not None else Mock(),
    )


def _sync_manager(rate_limited: bool) -> Mock:
    """A sync manager whose pull for the ahead peer starts fine and finishes
    instantly having done nothing — the rate-limit skip shape."""
    sm = Mock()
    sm.pull_from_peer.return_value = True
    sm.pull_in_flight.return_value = False
    sm.pull_rate_limited.return_value = rate_limited
    return sm


def _head(height: int, block_hash: str):
    return SimpleNamespace(height=height, hash=block_hash)


def _peers(monkeypatch, *urls: str):
    monkeypatch.setattr(settings, "gossip_mesh_peer_urls", ",".join(urls))


def _clock() -> tuple[list[float], object]:
    now = [1000.0]
    return now, lambda: now[0]


class TestRateLimitedPullSparesPeer:
    @pytest.mark.asyncio
    async def test_rate_limited_pull_neither_quarantines_nor_opens_gate(self, monkeypatch):
        """The drill2 repro: the pull is skipped by our own rate limiter, so
        the peer never had a chance. Pre-fix the peer was quarantined and —
        every ahead peer quarantined — the gate opened on the stale head.
        Post-fix the peer is spared, stays in the ahead check, and the gate
        remains CLOSED round after round."""
        _peers(monkeypatch, "wss://a.example/rpc/gossip/ws")
        monkeypatch.setattr(settings, "enable_block_production", True)
        monkeypatch.setattr(settings, "proposal_freshness_cache_ttl_seconds", 5.0)
        monkeypatch.setattr(settings, "proposal_freshness_peer_quarantine_seconds", 60.0)
        sync_manager = _sync_manager(rate_limited=True)
        p = _proposer(sync_manager)
        now, fake_clock = _clock()
        p._monotonic = fake_clock

        async def fetch(base: str):
            return {"height": 105, "hash": "0xahead"}

        p._freshness_fetch = fetch
        head = _head(100, "0xours")

        # 1) peer ahead → STALE, pull kicked and recorded
        assert await p._passes_freshness_gate(head) is False
        assert p._freshness_pulls == {"https://a.example": 100}

        # 2) pull finished, head unmoved, but the pull was rate-limited:
        #    no quarantine, and the ahead peer keeps the gate closed
        now[0] += 6.0
        assert await p._passes_freshness_gate(head) is False
        assert p._freshness_quarantined == {}
        assert metrics_registry._counters.get("proposal_freshness_peer_quarantined_total", 0.0) == 0.0
        assert metrics_registry._counters.get("proposal_freshness_pull_rate_limited_total") == 1.0

        # 3) round after round: the gate never opens while the peer is ahead
        now[0] += 6.0
        assert await p._passes_freshness_gate(head) is False
        assert p._freshness_quarantined == {}

    @pytest.mark.asyncio
    async def test_two_rate_limited_peers_neither_quarantined(self, monkeypatch):
        """The audit's exact shape: both ahead peers' pulls are skipped, both
        must survive — pre-fix both were quarantined within ten seconds and
        the node proposed on its stale head."""
        _peers(monkeypatch, "wss://a.example/rpc/gossip/ws", "wss://b.example/rpc/gossip/ws")
        monkeypatch.setattr(settings, "enable_block_production", True)
        monkeypatch.setattr(settings, "proposal_freshness_cache_ttl_seconds", 0.0)
        monkeypatch.setattr(settings, "proposal_freshness_peer_quarantine_seconds", 60.0)
        sync_manager = _sync_manager(rate_limited=True)
        p = _proposer(sync_manager)
        now, fake_clock = _clock()
        p._monotonic = fake_clock

        async def fetch(base: str):
            return {"height": 105, "hash": "0xahead"}

        p._freshness_fetch = fetch
        head = _head(100, "0xours")
        assert await p._passes_freshness_gate(head) is False
        # both peers got their pull kicked across successive checks
        assert await p._passes_freshness_gate(head) is False
        assert await p._passes_freshness_gate(head) is False
        assert p._freshness_quarantined == {}
        assert metrics_registry._counters.get("proposal_freshness_peer_quarantined_total", 0.0) == 0.0

    @pytest.mark.asyncio
    async def test_real_failed_pull_still_quarantines(self, monkeypatch):
        """Control: when the pull really ran and the head did not move, the
        peer is genuinely useless to us — the quarantine escape hatch is
        preserved exactly for that case."""
        _peers(monkeypatch, "wss://a.example/rpc/gossip/ws")
        monkeypatch.setattr(settings, "enable_block_production", True)
        monkeypatch.setattr(settings, "proposal_freshness_cache_ttl_seconds", 5.0)
        monkeypatch.setattr(settings, "proposal_freshness_peer_quarantine_seconds", 60.0)
        sync_manager = _sync_manager(rate_limited=False)
        p = _proposer(sync_manager)
        now, fake_clock = _clock()
        p._monotonic = fake_clock

        async def fetch(base: str):
            return {"height": 105, "hash": "0xahead"}

        p._freshness_fetch = fetch
        head = _head(100, "0xours")
        assert await p._passes_freshness_gate(head) is False
        now[0] += 6.0
        # pull ran, head unmoved → quarantine → escape hatch opens
        assert await p._passes_freshness_gate(head) is True
        assert "https://a.example" in p._freshness_quarantined


# ---------------------------------------------------------------------------
# ChainSync level: the skip is recorded per source, cleared by a real pull
# ---------------------------------------------------------------------------


def _h(height):
    return "0x" + hashlib.sha256(f"ours|{height}".encode()).hexdigest()


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rl.db'}", echo=False)
    chain_metadata.create_all(engine)

    @contextmanager
    def _factory():
        with Session(engine) as session:
            yield session

    try:
        yield _factory
    finally:
        engine.dispose()


def _seed_chain(session_factory, heights=5):
    parent = "0x00"
    with session_factory() as session:
        for height in range(heights):
            block_hash = _h(height)
            session.add(
                Block(
                    chain_id=CHAIN,
                    height=height,
                    hash=block_hash,
                    parent_hash=parent,
                    proposer="proposer-a",
                    timestamp=datetime(2026, 1, 1, 0, 0, height),
                    tx_count=0,
                )
            )
            parent = block_hash
        session.commit()


class _AheadHeadClient:
    """Serves a head taller than the local chain (height 6 vs local 4) and an
    empty blocks-range — the rate-limit pins never reach the import, and the
    clearing pin only needs the throttle to pass; the empty range then ends
    the import cleanly with nothing imported."""

    async def get(self, url, **kwargs):
        payload = [] if "blocks-range" in url else {"height": 6, "hash": _h(6)}

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return payload

        return _Resp()

    def stream(self, method, url, **kwargs):
        import json as _json

        body = _json.dumps([]).encode() if "blocks-range" in url else _json.dumps({"height": 6, "hash": _h(6)}).encode()

        class _StreamResp:
            def raise_for_status(self):
                return None

            async def aiter_bytes(self):
                yield body

        class _StreamCtx:
            async def __aenter__(self):
                return _StreamResp()

            async def __aexit__(self, *exc):
                return False

        return _StreamCtx()

    async def aclose(self):
        return None


def _sync(session_factory, client):
    sync = ChainSync(session_factory, chain_id=CHAIN, validate_signatures=False)
    sync._client = client  # type: ignore[assignment]
    return sync


class TestRateLimitedSkipRecorded:
    @pytest.mark.asyncio
    async def test_rate_limited_skip_recorded_per_source(self, session_factory):
        _seed_chain(session_factory)
        sync = _sync(session_factory, _AheadHeadClient())
        sync._last_bulk_sync_time = int(time.time())  # a pull just ran — throttled
        assert await sync.bulk_import_from(PEER) == 0
        assert sync.bulk_pull_rate_limited(PEER) is True

    @pytest.mark.asyncio
    async def test_flag_cleared_when_a_real_pull_passes_the_throttle(self, session_factory):
        """Once a pull from the same source is actually attempted — passes the
        rate check — the source has had its fair chance; the flag clears even
        when the import itself then fails."""
        _seed_chain(session_factory)
        sync = _sync(session_factory, _AheadHeadClient())
        sync._last_bulk_sync_time = int(time.time())
        assert await sync.bulk_import_from(PEER) == 0
        assert sync.bulk_pull_rate_limited(PEER) is True
        sync._last_bulk_sync_time = 0  # throttle window expired
        await sync.bulk_import_from(PEER)
        assert sync.bulk_pull_rate_limited(PEER) is False

    @pytest.mark.asyncio
    async def test_never_limited_source_reports_false(self, session_factory):
        sync = _sync(session_factory, _AheadHeadClient())
        assert sync.bulk_pull_rate_limited(PEER) is False


# ---------------------------------------------------------------------------
# sync-manager wiring: the gate's probe reaches the ChainSync record
# ---------------------------------------------------------------------------


class TestManagerWiring:
    def test_pull_rate_limited_delegates_to_chain_sync(self):
        manager = SyncManager.__new__(SyncManager)
        chain_sync = Mock()
        chain_sync.bulk_pull_rate_limited.return_value = True
        manager._chain_states = {CHAIN: ChainSyncState(chain_id=CHAIN, chain_sync=chain_sync)}
        assert manager.pull_rate_limited(CHAIN, PEER) is True
        chain_sync.bulk_pull_rate_limited.assert_called_once_with(PEER)

    def test_pull_rate_limited_unknown_chain_is_false(self):
        manager = SyncManager.__new__(SyncManager)
        manager._chain_states = {}
        assert manager.pull_rate_limited(CHAIN, PEER) is False
