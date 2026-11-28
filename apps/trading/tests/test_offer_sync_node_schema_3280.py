"""Pins for #3280 (AUDIT-TRADING-OFFER-SYNC-READS-KEYS-NODE-NEVER-SENDS).

``OfferSyncService._sync_chain_once`` read ``price``/``provider``/
``capacity`` from ``/rpc/gpus`` rows, but the node emits the
gpu_resources.py schema: ``price_per_hour``/``miner_id``/``registered_by``/
``active_allocations``. Every synced GPU was cached as price=0,
provider='', quantity=1, status=available — a fully allocated GPU looked
bookable and ``discover_offers(max_price=...)`` saw the whole market as
free. These fixtures copy the node's row shape verbatim so a node-side
key rename fails here.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock


def _node_gpu_row(**overrides) -> dict:
    """Row shape emitted by gpu_resources.py /rpc/gpus."""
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


async def _sync(rows: list[dict]):
    from aitbc.trading.offer_cache import OfferCache
    from trading_service.services.offer_sync_service import OfferSyncService

    svc = OfferSyncService(AsyncMock(), cache=OfferCache(), blockchain_client=_FakeChainRPC(rows))
    await svc.sync_chain("ait-hub")
    return svc


class TestNodeSchemaMapping:
    async def test_price_provider_and_status_come_from_node_keys(self) -> None:
        svc = await _sync([_node_gpu_row()])
        offer = svc._cache.get_offer("gpu-1", "ait-hub")  # noqa: SLF001
        assert offer is not None
        assert offer.price == Decimal("1.00000000")
        assert offer.provider == "miner-9"
        assert offer.status == "available"  # 'active' wire spelling aliases to available
        assert offer.quantity == 1

    async def test_allocated_gpu_is_reserved_not_available(self) -> None:
        svc = await _sync([_node_gpu_row(gpu_id="gpu-busy", active_allocations=1)])
        offer = svc._cache.get_offer("gpu-busy", "ait-hub")  # noqa: SLF001
        assert offer is not None
        assert offer.status == "reserved"

    async def test_discovery_price_filter_sees_real_price(self) -> None:
        """A max_price below the real price must hide the GPU — pre-fix the
        cached price was 0 so every offer passed every filter."""
        from aitbc.trading.offer_types import OfferDiscoveryRequest

        svc = await _sync([_node_gpu_row()])
        result = await svc.discover_offers(OfferDiscoveryRequest(source_chain="ait-hub", max_price=Decimal("0.5")))
        assert all(o.offer_id != "gpu-1" for o in result.offers)

    async def test_registered_by_fallback_when_miner_id_absent(self) -> None:
        row = _node_gpu_row(gpu_id="gpu-2")
        del row["miner_id"]
        svc = await _sync([row])
        offer = svc._cache.get_offer("gpu-2", "ait-hub")  # noqa: SLF001
        assert offer is not None
        assert offer.provider == "0xregistrar"

    async def test_missing_price_key_still_rejected_by_2835_guard(self) -> None:
        """A row with neither price_per_hour nor price stays price=0 — and a
        malformed price_per_hour is skipped, not cached."""
        svc = await _sync(
            [
                _node_gpu_row(gpu_id="gpu-noprice", price_per_hour="not-a-number"),
                _node_gpu_row(gpu_id="gpu-ok", price_per_hour="0.25"),
            ]
        )
        assert svc._cache.get_offer("gpu-noprice", "ait-hub") is None  # noqa: SLF001
        ok = svc._cache.get_offer("gpu-ok", "ait-hub")  # noqa: SLF001
        assert ok is not None
        assert ok.price == Decimal("0.25")
