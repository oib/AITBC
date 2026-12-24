"""#5262 AUDIT-TRADE-OFFER-CACHE-GAP-1 — after 5 minutes without a sync,
offers are announced again and removals are never announced.

The audit's matrix: offers live in the cache for 5 minutes
(offer_cache_ttl_seconds, 300). Syncs are on-demand, so gaps longer
than the TTL are normal. When the next sync finally runs, the cache has
forgotten everything it announced — so an unchanged chain re-announces
every offer as "created", and an offer that disappeared produces no
"deleted" (there is nothing left in the cache to reconcile against).

Root design confusion: the cache TTL is a SERVING-freshness bound, but
#5173 built the announcement baseline on cache presence. The sync's
memory of what it announced must not evaporate with the serving TTL —
it is the reconciliation baseline, and it must survive until the next
sync however far apart syncs are.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from .test_offer_sync_coherence_5173 import _EventCapture, _FakeChainRPC, _node_gpu_row


def _three_rows() -> list[dict]:
    return [
        _node_gpu_row(gpu_id="gpu-1"),
        _node_gpu_row(gpu_id="gpu-2", miner_id="miner-8"),
        _node_gpu_row(gpu_id="gpu-3", miner_id="miner-10"),
    ]


async def _sync_svc(rows, capture, monkeypatch=None):
    from aitbc.trading.offer_cache import OfferCache
    from trading_service.config import settings
    from trading_service.services.offer_sync_service import OfferSyncService

    if monkeypatch is not None:
        # The audit's 300s TTL compressed to a fraction of a second — set
        # BEFORE any sync writes, because the expiry deadline is baked in
        # at write time. The gap tests then pass real time through the real
        # expiry machinery.
        monkeypatch.setattr(settings, "offer_cache_ttl_seconds", 0.2)
    cache = OfferCache()
    svc = OfferSyncService(AsyncMock(), cache=cache, blockchain_client=_FakeChainRPC(rows))
    svc.event_callback = capture
    return svc


async def _gap_expire(seconds: float = 0.35):
    """Let the compressed TTL pass — the audit's 400-second gap."""
    import asyncio

    await asyncio.sleep(seconds)


async def test_p1_unchanged_chain_after_gap_is_silent(monkeypatch) -> None:
    """Audit row 3: gap 400s, chain unchanged — subscribers must hear
    NOTHING. Pre-fix all three offers re-announce as 'created'."""
    capture = _EventCapture()
    svc = await _sync_svc(_three_rows(), capture, monkeypatch)
    await svc.sync_chain("ait-hub")
    assert len([e for e in capture.events if e.event_type == "created"]) == 3, "setup: first sync announces"
    capture.events.clear()

    await _gap_expire()
    await svc.sync_chain("ait-hub")
    assert not capture.events, (
        f"unchanged chain after a TTL-gap re-announced: {[(e.event_type, e.offer_id) for e in capture.events]}"
    )


async def test_p2_disappeared_offer_after_gap_announces_deleted(monkeypatch) -> None:
    """Audit row 4: gap 400s, one of three offers gone — exactly one
    'deleted' for the missing offer, no 'created' for the survivors.
    Pre-fix: created for the two survivors, no deleted at all."""
    capture = _EventCapture()
    svc = await _sync_svc(_three_rows(), capture, monkeypatch)
    await svc.sync_chain("ait-hub")
    capture.events.clear()

    await _gap_expire()
    svc._blockchain = _FakeChainRPC([r for r in _three_rows() if r["gpu_id"] != "gpu-2"])  # noqa: SLF001
    await svc.sync_chain("ait-hub")

    deleted = [e for e in capture.events if e.event_type == "deleted"]
    assert [e.offer_id for e in deleted] == ["gpu-2"], (
        f"exactly one deletion for the vanished offer: {[(e.event_type, e.offer_id) for e in capture.events]}"
    )
    created = [e for e in capture.events if e.event_type == "created"]
    assert not created, f"surviving unchanged offers re-announced: {[e.offer_id for e in created]}"


async def test_p3_immediate_unchanged_resync_stays_silent(monkeypatch) -> None:
    """Control: the #5173 debounce is intact — an immediate unchanged
    re-sync announces nothing (baseline and cache agree)."""
    capture = _EventCapture()
    svc = await _sync_svc(_three_rows(), capture)
    await svc.sync_chain("ait-hub")
    capture.events.clear()
    await svc.sync_chain("ait-hub")
    assert not capture.events, f"immediate unchanged re-sync emitted: {[e.event_type for e in capture.events]}"


async def test_p4_immediate_deletion_still_announced(monkeypatch) -> None:
    """Control: the immediate-gap deletion path of #5173 is unchanged."""
    capture = _EventCapture()
    svc = await _sync_svc(_three_rows(), capture)
    await svc.sync_chain("ait-hub")
    capture.events.clear()
    svc._blockchain = _FakeChainRPC([r for r in _three_rows() if r["gpu_id"] != "gpu-2"])  # noqa: SLF001
    await svc.sync_chain("ait-hub")
    deleted = [e for e in capture.events if e.event_type == "deleted" and e.offer_id == "gpu-2"]
    assert deleted, "immediate deletion no longer announced"


async def test_p5_content_change_across_gap_is_updated_not_created(monkeypatch) -> None:
    """A price change observed across a TTL-gap is 'updated' — the offer
    is known, its content moved. Re-announcing it as 'created' would
    duplicate it in subscriber views."""
    capture = _EventCapture()
    svc = await _sync_svc(_three_rows(), capture, monkeypatch)
    await svc.sync_chain("ait-hub")
    capture.events.clear()

    await _gap_expire()
    rows = _three_rows()
    rows[0]["price_per_hour"] = "9.00000000"
    svc._blockchain = _FakeChainRPC(rows)  # noqa: SLF001
    await svc.sync_chain("ait-hub")

    updated = [e for e in capture.events if e.event_type == "updated" and e.offer_id == "gpu-1"]
    assert updated, (
        f"price change across the gap not announced as updated: {[(e.event_type, e.offer_id) for e in capture.events]}"
    )
    created = [e for e in capture.events if e.event_type == "created" and e.offer_id == "gpu-1"]
    assert not created, "the changed offer was re-announced as created — subscriber views duplicate it"
    silence = [e for e in capture.events if e.offer_id in ("gpu-2", "gpu-3")]
    assert not silence, f"untouched offers must stay silent: {[(e.event_type, e.offer_id) for e in silence]}"
