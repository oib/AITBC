"""Pins for #3288 — Meilisearch offer-search backend defects.

Three defects in the (off-by-default) meilisearch backend:
1. Filter string interpolation of ``chain_id``/``service_type`` — a quote
   broke out of the filter clause.
2. Documents keyed by bare ``offer_id`` — the same offer_id on two chains
   overwrote itself.
3. Blocking meilisearch client calls inside async event handlers.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from decimal import Decimal
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "apps" / "trading" / "src"))

from aitbc.trading.offer_types import SyncedOffer  # noqa: E402
from trading_service.services.offer_search_service import OfferSearchService  # noqa: E402


def _offer(offer_id: str = "gpu-1", chain_id: str = "bc-2") -> SyncedOffer:
    return SyncedOffer(
        offer_id=offer_id,
        chain_id=chain_id,
        provider="prov",
        service_type="gpu_market",
        price=Decimal("1.5"),
        quantity=1,
        status="available",
        attributes={"model": "h100"},
    )


class _FakeIndex:
    def __init__(self) -> None:
        self.added: list[tuple[list[dict], str | None]] = []
        self.deleted_ids: list[str] = []
        self.filter_deleted: list[dict] = []
        self.search_calls: list[dict] = []
        self.search_hits: list[dict] = []
        self.add_thread: int | None = None

    def add_documents(self, docs, primary_key=None):
        self.add_thread = threading.get_ident()
        self.added.append((docs, primary_key))
        return {"taskUid": 1}

    def delete_document(self, doc_id):
        self.deleted_ids.append(doc_id)
        return {"taskUid": 2}

    def delete_documents(self, query):
        self.filter_deleted.append(query)
        return {"taskUid": 3}

    def search(self, query, params):
        self.search_calls.append({"query": query, **(params or {})})
        return {"hits": self.search_hits}


class _FakeClient:
    def __init__(self, index):
        self._index = index

    def index(self, name):
        return self._index


def _meili_service() -> tuple[OfferSearchService, _FakeIndex]:
    svc = OfferSearchService(enabled=False)
    idx = _FakeIndex()
    svc._enabled = True
    svc._client = _FakeClient(idx)
    return svc, idx


def test_filter_values_are_escaped() -> None:
    svc, idx = _meili_service()
    svc.search(chain_id='bc"2 OR chain_id = "x', service_type='gpu" OR 1=1')
    flt = idx.search_calls[0]["filter"]
    # the injected quote must be escaped, not terminate the clause
    assert 'chain_id = "bc\\"2 OR chain_id = \\"x"' in flt
    assert 'service_type = "gpu\\" OR 1=1"' in flt


def test_documents_keyed_by_chain_and_offer() -> None:
    svc, idx = _meili_service()
    svc.index_offer(_offer("gpu-1", chain_id="bc-2"))
    svc.index_offer(_offer("gpu-1", chain_id="bc-3"))
    docs, primary_key = idx.added[0]
    assert primary_key == "search_key"
    keys = {doc["search_key"] for docs_, _ in idx.added for doc in docs_}
    assert keys == {"bc-2:gpu-1", "bc-3:gpu-1"}


def test_delete_uses_composite_key() -> None:
    svc, idx = _meili_service()
    svc.delete_offer("gpu-1", "bc-2")
    assert idx.deleted_ids == ["bc-2:gpu-1"]


def test_search_hits_do_not_leak_search_key() -> None:
    svc, idx = _meili_service()
    idx.search_hits = [
        {
            "search_key": "bc-2:gpu-1",
            "offer_id": "gpu-1",
            "chain_id": "bc-2",
            "provider": "prov",
            "service_type": "gpu_market",
            "price": "1.5",
            "quantity": 1,
            "status": "available",
            "attributes": {},
        }
    ]
    hits = svc.search(chain_id="bc-2")
    assert len(hits) == 1
    assert hits[0].offer_id == "gpu-1"
    assert hits[0].chain_id == "bc-2"
    assert "search_key" not in hits[0].attributes


@pytest.mark.asyncio
async def test_index_offer_does_not_block_event_loop() -> None:
    svc, idx = _meili_service()
    loop_thread = threading.get_ident()
    svc.index_offer(_offer())
    # let the to_thread task run
    for _ in range(100):
        if idx.add_thread is not None:
            break
        await asyncio.sleep(0.01)
    assert idx.add_thread is not None, "meili add_documents never ran"
    assert idx.add_thread != loop_thread, "blocking meili call ran on the event-loop thread"


@pytest.mark.asyncio
async def test_close_cancels_pending() -> None:
    svc, _ = _meili_service()
    svc.index_offer(_offer())
    svc.close()
    assert svc._pending_meili == set()
