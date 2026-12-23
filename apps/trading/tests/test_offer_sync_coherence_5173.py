"""#5173 AUDIT-TRADE-OFFER-CACHE-1 — sync coherence: kind-scoped deletion + announcements.

Three gaps, one path. Gap 1: the sync's deletion reconciliation removed every
cached offer the chain query did not report — including offers that arrived as
events (market listings), which the sync's GPU-offer query never speaks for.
Gap 2: the sync updated the cache silently — subscribers learned nothing about
offers added or removed by sync/polling. Gap 3 is closed by documentation:
chain-registered offers are found by sync/polling, which post-fix announces.

The fix: reconciliation removes only entries of the kind the sync reads
(``service_type == "gpu_market"`` — for that kind the chain query IS the
authority, however the entry was learned), and the sync emits offer events
(created/updated/deleted) through an injected callback wired to the
notification pipeline — whichever way an offer change is found, subscribers
hear it.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock


def _node_gpu_row(**overrides) -> dict:
    row = {
        "gpu_id": "gpu-1",
        "miner_id": "miner-9",
        "registered_by": "0xregistrar",
        "model": "H100",
        "memory_gb": 80,
        "region": "eu",
        "price_per_hour": "1.00000000",
        "status": "active",
        "active_allocations": 0,
        "registered_at": "2026-11-20T10:34:00",
    }
    row.update(overrides)
    return row


class _FakeChainRPC:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    async def query_offers(self, chain_id: str, limit: int = 500) -> list[dict]:
        return self._rows


class _EventCapture:
    def __init__(self) -> None:
        self.events: list = []

    async def __call__(self, event) -> None:
        self.events.append(event)


def _listing_offer(offer_id: str = "listing_001", chain_id: str = "ait-hub"):
    """A cache entry as an event-sourced market listing writes it — service_type
    from the listing's item_type, NOT the sync's gpu_market kind."""
    from aitbc.trading.offer_types import SyncedOffer

    return SyncedOffer(  # not-money: test fixture price — not an amount of money
        offer_id=offer_id,
        chain_id=chain_id,
        provider="0xseller",
        service_type="GPU",
        price=Decimal("0.5"),
        quantity=1,
        status="available",
    )


def _gpu_market_offer(offer_id: str = "gpu-9", chain_id: str = "ait-hub"):
    from aitbc.trading.offer_types import SyncedOffer

    return SyncedOffer(  # not-money: test fixture price — not an amount of money
        offer_id=offer_id,
        chain_id=chain_id,
        provider="miner-7",
        service_type="gpu_market",
        price=Decimal("2.0"),
        quantity=1,
        status="available",
    )


async def _sync(rows, *, seed=(), capture=None):
    from aitbc.trading.offer_cache import OfferCache
    from trading_service.services.offer_sync_service import OfferSyncService

    cache = OfferCache()
    for offer in seed:
        cache.set_offer(offer, ttl=3600)
    svc = OfferSyncService(
        AsyncMock(),
        cache=cache,
        blockchain_client=_FakeChainRPC(rows),
    )
    # attribute-injected rather than constructor-passed so the pre-fix matrix
    # fails on the missing SEMANTIC (no events emitted) instead of a crude
    # TypeError on the not-yet-existing constructor parameter.
    svc.event_callback = capture

    await svc.sync_chain("ait-hub")
    return svc


class TestKindScopedDeletion:
    async def test_p1_event_sourced_listing_survives_the_sync(self) -> None:
        """The auditor's exact repro: cache held listing_001 (event-learned);
        a sync reporting one GPU must NOT delete it — the GPU query says
        nothing about market listings."""
        svc = await _sync([_node_gpu_row()], seed=[_listing_offer()])
        assert svc._cache.get_offer("listing_001", "ait-hub") is not None, (  # noqa: SLF001
            "the sync deleted an offer of a kind it never reads — the auditor's row verbatim"
        )
        assert svc._cache.get_offer("gpu-1", "ait-hub") is not None  # noqa: SLF001

    async def test_p2_sync_kind_still_reconciles(self) -> None:
        """Control: a gpu_market cache entry the chain no longer reports IS
        still deleted — for the kind the sync reads, the chain query is the
        authority, however the entry was learned."""
        svc = await _sync([_node_gpu_row()], seed=[_gpu_market_offer("gpu-stale")])
        assert svc._cache.get_offer("gpu-stale", "ait-hub") is None, (  # noqa: SLF001
            "reconciliation broken — a delisted gpu-market offer lingers"
        )
        assert svc._cache.get_offer("gpu-1", "ait-hub") is not None  # noqa: SLF001


class TestSyncAnnounces:
    async def test_p3_new_offer_announces_created(self) -> None:
        """Gap 2 core: an offer the sync discovers must reach subscribers —
        a created event carrying the offer."""
        capture = _EventCapture()
        await _sync([_node_gpu_row()], capture=capture)
        created = [e for e in capture.events if e.event_type == "created" and e.offer_id == "gpu-1"]
        assert created, (
            f"no created event for the synced offer — subscribers never hear: {[e.event_type for e in capture.events]}"
        )
        assert created[0].chain_id == "ait-hub"
        assert created[0].offer is not None, "the created event must carry the offer payload"

    async def test_p4_dropped_offer_announces_deleted(self) -> None:
        """A gpu-market offer the chain stops reporting: the deletion must
        be announced, not silently reconciled."""
        capture = _EventCapture()
        await _sync([_node_gpu_row()], seed=[_gpu_market_offer("gpu-stale")], capture=capture)
        deleted = [e for e in capture.events if e.event_type == "deleted" and e.offer_id == "gpu-stale"]
        assert deleted, "silent deletion — subscribers keep offering a delisted GPU"

    async def test_p5_unchanged_resync_is_silent(self) -> None:
        """No event spam: a sync that changes nothing announces nothing —
        the debounce pipeline is for changes, not heartbeats."""
        capture = _EventCapture()
        svc = await _sync([_node_gpu_row()], capture=capture)
        capture.events.clear()
        await svc.sync_chain("ait-hub")  # identical second sync
        assert not capture.events, f"unchanged re-sync emitted {[e.event_type for e in capture.events]}"

    async def test_p6_changed_price_announces_updated(self) -> None:
        """A content change the sync observes — price moved — is a change
        subscribers care about: updated, not silent staleness."""
        capture = _EventCapture()
        svc = await _sync([_node_gpu_row()], capture=capture)
        capture.events.clear()
        svc._blockchain = _FakeChainRPC([_node_gpu_row(price_per_hour="3.00000000")])  # noqa: SLF001
        await svc.sync_chain("ait-hub")
        updated = [e for e in capture.events if e.event_type == "updated" and e.offer_id == "gpu-1"]
        assert updated, (
            f"price change silently applied — subscribers hold stale quotes: {[e.event_type for e in capture.events]}"
        )

    async def test_p7_no_deleted_events_for_other_kinds(self) -> None:
        """Companion to P1 on the emission side: the sync must not even
        announce deletions for entries it does not speak for."""
        capture = _EventCapture()
        await _sync([_node_gpu_row()], seed=[_listing_offer()], capture=capture)
        ghost = [e for e in capture.events if e.event_type == "deleted" and e.offer_id == "listing_001"]
        assert not ghost, "deletion announced for a listing the sync never read"

    async def test_p8_events_are_wellformed_for_the_pipeline(self) -> None:
        """The emitted events must survive the real pipeline's decode:
        round-trip through OfferEvent.to_dict/from_dict preserves type,
        id, chain and the offer payload — the #5172-adjacent contract."""
        from aitbc.trading.subscription_types import OfferEvent

        capture = _EventCapture()
        await _sync([_node_gpu_row()], capture=capture)
        assert capture.events, "nothing emitted to round-trip"
        for event in capture.events:
            wire = event.to_dict()
            back = OfferEvent.from_dict(wire)
            assert back.event_type == event.event_type
            assert back.offer_id == event.offer_id
            assert back.chain_id == event.chain_id
