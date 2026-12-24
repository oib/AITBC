"""Offer sync service for cross-chain offer synchronization (v0.8.1 §B2).

Polls registered chains for GPU/compute offers, caches them in OfferCache
(Agent A A3), detects staleness, and resolves conflicts (source-chain-wins).

The sync loop runs per-chain at configurable intervals. Incremental sync
tracks ``last_sync`` per chain and only fetches offers changed since then.
Conflict resolution: the offer from its source chain is authoritative —
if the same offer_id appears on multiple chains, the source chain's version
wins.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from aitbc.market.blockchain_rpc import BlockchainRPCClient
from aitbc.trading.offer_cache import OfferCache, get_offer_cache
from aitbc.trading.offer_types import (
    _STATUS_ALIASES,
    OfferDiscoveryRequest,
    OfferDiscoveryResult,
    OfferSyncStatus,
    OfferSyncStatusEntry,
    SyncedOffer,
    parse_offer_price,
)

from ..config import settings
from ..domain.inter_chain import IslandRegistryEntry

logger = logging.getLogger(__name__)

# Expected failure surface for the per-chain sync fallback below: HTTP/RPC
# I/O from the blockchain client (httpx), sqlalchemy session errors, offer
# decode/Decimal failures, and data-shape errors. RuntimeError covers
# abort-style raises; genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    SQLAlchemyError,
)

# Offer statuses that must never be served to clients (#1567): the chain
# keeps deactivated/withdrawn registrations visible via /rpc/gpus, and the
# cache stores them verbatim — but discovery and the cache listing filter
# them out unless the caller asks for that status explicitly.
_NON_DISCOVERABLE_OFFER_STATUSES = frozenset({"deactivated", "inactive", "delisted", "expired", "cancelled"})

# Page size passed to ``BlockchainRPCClient.query_offers`` — a response this
# large may be truncated, so deletion reconciliation must not run on it
# (#1567): offers past the cut would look "absent" and be wrongly deleted.
_SYNC_PAGE_LIMIT = 500

# #1680: /v1/trading/offers/sync accepts an arbitrary chain_id, so both
# per-chain tracking dicts grew without bound. Cap them LRU-style; entries
# beyond the cap are evicted oldest-first (locks only while unlocked,
# status entries only while not syncing).
_MAX_TRACKED_CHAINS = 256


def _baseline_content_changed(prior_content: dict, fresh: SyncedOffer) -> bool:
    """The subscriber-meaningful content fields — price, quantity, status —
    compared between the announcement baseline and the fresh chain read.
    ``last_synced``/sync metadata move every sync and must not count, or
    every sync would spam updated events for nothing. A baseline entry
    that fails to parse compares as changed — one honest updated event
    beats a silent content drift."""
    try:
        prior_price = Decimal(str(prior_content.get("price", "")))
    except (InvalidOperation, ValueError, TypeError):
        return True
    return (
        prior_price != fresh.price
        or prior_content.get("quantity") != fresh.quantity
        or prior_content.get("status") != fresh.status
    )


def _map_node_gpu_offer(offer_data: dict[str, Any]) -> dict[str, Any]:
    """Map one ``GET /rpc/gpus`` row onto the fields ``SyncedOffer`` consumes.

    #3280: the node emits the gpu_resources.py schema — ``price_per_hour``,
    ``miner_id``/``registered_by``, ``active_allocations`` — never the
    invented ``price``/``provider``/``capacity`` keys the sync used to read,
    so every GPU was cached as free, anonymous and available. ``price``/
    ``provider``/``capacity`` remain as fallbacks for non-node producers.
    A GPU with open allocations is ``reserved``, not ``available`` (#1566).
    """
    try:
        allocations = int(offer_data.get("active_allocations") or 0)
    except (TypeError, ValueError):
        allocations = 0
    status = str(offer_data.get("status", "available"))
    if allocations > 0 and status in ("available", "active"):
        status = "reserved"
    try:
        quantity = int(offer_data.get("capacity", offer_data.get("quantity", 1)))
    except (TypeError, ValueError):
        quantity = 1
    return {
        "price_raw": offer_data.get("price_per_hour", offer_data.get("price", 0)),
        "provider": str(
            offer_data.get("miner_id")
            or offer_data.get("registered_by")
            or offer_data.get("provider")
            or offer_data.get("owner")
            or ""
        ),
        "quantity": quantity,
        "status": status,
    }


class OfferSyncService:
    """Service for synchronizing offers across AITBC chains."""

    # #1680 residual: ``get_offer_sync_service`` builds a fresh instance per
    # request, so per-instance locks never single-flighted concurrent HTTP
    # syncs — two requests each ran a full 500-offer sync for the same chain.
    # The lock registry is process-global (one event loop per service
    # process; the OfferCache/Redis data layer was already shared). Status
    # entries are shared the same way (#2471): ``get_offer_sync_service``
    # builds a fresh instance per request, so per-instance status left
    # ``GET /v1/trading/offers/sync-status`` permanently empty — the sync
    # wrote entries on the POST's throwaway instance and the GET read a
    # different one. One event loop per service process; per-chain entries
    # are disjoint and single-flight locks already serialize same-chain
    # syncs, so sharing is safe.
    # asyncio locks bind to a loop lazily on first contention, so tests on
    # fresh loops keep working while uncontended.
    _sync_locks: ClassVar[OrderedDict[str, asyncio.Lock]] = OrderedDict()
    _sync_status: ClassVar[OrderedDict[str, OfferSyncStatusEntry]] = OrderedDict()

    def __init__(
        self,
        session: AsyncSession,
        cache: OfferCache | None = None,
        blockchain_client: BlockchainRPCClient | None = None,
        event_callback: Any | None = None,
    ) -> None:
        self.session = session
        # #5173: sync-observed offer changes are announced through this
        # callback (wired to the notification pipeline at the construction
        # sites) — whichever way a change is found, subscribers hear it.
        self.event_callback = event_callback
        # #3834: per-request instances must share one OfferCache — a fresh
        # OfferCache() per request leaked a redis client/pool/socket each
        # time (never closed). Explicit ``cache`` args still win.
        self._cache = cache or get_offer_cache()
        self._blockchain = blockchain_client or BlockchainRPCClient(
            rpc_url=settings.blockchain_rpc_url,
            timeout=settings.http_timeout,
            api_key=settings.blockchain_rpc_api_key,
        )
        # Single-flight locks, one per chain (#1567): ``is_syncing`` flags
        # were written but never read as a guard, so N concurrent discovers
        # each ran a full sync. ``lock.locked()`` + ``async with`` is atomic
        # in asyncio — no await between check and acquire. Shared across
        # instances via the class attribute above (#1680 residual).

    def _sync_lock_for(self, chain_id: str) -> asyncio.Lock:
        """Single-flight lock per chain, LRU-bounded (#1680).

        A lock is only evicted while unlocked — evicting a held lock would
        let a second sync for the same chain start. If every tracked lock is
        held the dict may exceed the cap by the number of in-flight syncs,
        which is itself bounded by request concurrency.
        """
        locks = self._sync_locks
        lock = locks.get(chain_id)
        if lock is not None:
            locks.move_to_end(chain_id)
            return lock
        while len(locks) >= _MAX_TRACKED_CHAINS:
            evicted = False
            for cid in list(locks.keys()):
                if len(locks) < _MAX_TRACKED_CHAINS:
                    break
                if not locks[cid].locked():
                    del locks[cid]
                    evicted = True
            if not evicted:
                break
        lock = asyncio.Lock()
        locks[chain_id] = lock
        return lock

    def _search_index(self) -> Any | None:
        """Resolve the process OfferSearchService singleton lazily (#2470).

        Sync instances are built per request and cannot hold the search
        service at construction without a circular import through
        ``trading_service.state``; resolving at call time covers every
        construction site uniformly. Returns None outside the app context —
        indexing is then skipped, never fatal to the sync itself.
        """
        try:
            from ..state import get_search_service

            return get_search_service()
        # indexing must never break a sync
        except Exception:  # noqa: BLE001
            return None

    def _index_offer_for_search(self, offer: SyncedOffer) -> None:
        index = self._search_index()
        if index is not None:
            try:
                index.index_offer(offer)
            # search indexing is best-effort
            except Exception:  # noqa: BLE001
                logger.debug("Search indexing skipped for offer %s", offer.offer_id)

    def _unindex_offer_for_search(self, offer_id: str, chain_id: str) -> None:
        index = self._search_index()
        if index is not None:
            try:
                index.delete_offer(offer_id, chain_id)
            # search indexing is best-effort
            except Exception:  # noqa: BLE001
                logger.debug("Search unindex skipped for offer %s", offer_id)

    @property
    def cache(self) -> OfferCache:
        """The underlying OfferCache instance."""
        return self._cache

    async def sync_chain(self, chain_id: str) -> dict[str, Any]:
        """Sync offers from a single chain — single-flight per chain (#1567).

        A caller arriving while a sync for the same chain is running gets
        ``skipped: sync_in_progress`` instead of queueing a duplicate
        500-offer sync behind the lock.
        """
        lock = self._sync_lock_for(chain_id)
        if lock.locked():
            logger.info("Offer sync for chain %s already in progress — skipping", chain_id)
            return {"chain_id": chain_id, "skipped": "sync_in_progress", "synced": 0}
        async with lock:
            return await self._sync_chain_once(chain_id)

    async def _emit_offer_event(self, event_type: str, chain_id: str, offer: SyncedOffer | None, offer_id: str) -> None:
        """Announce one sync-observed offer change through the injected
        callback (#5173). Fire-and-contain: a broken callback must never
        break the sync itself — the cache write is already the truth."""
        if self.event_callback is None:
            return
        try:
            from aitbc.trading.subscription_types import OfferEvent

            event = OfferEvent(
                event_type=event_type,
                offer_id=offer_id,
                chain_id=chain_id,
                offer=offer,
                timestamp=datetime.now(UTC).isoformat(),
                source="offer-sync",
            )
            result = self.event_callback(event)
            if asyncio.iscoroutine(result):
                await result
        except _OPS_ERRORS as e:
            logger.warning("offer event emission failed for %s on %s: %s", offer_id, chain_id, e)

    async def _reconcile_sync_kind(self, chain_id: str, seen_ids: set[str], baseline: dict[str, dict]) -> int:
        """Deletion reconciliation for one sync pass (#5173 extracted for the
        complexity ratchet). Removes only offers of the kind this sync reads —
        gpu_market. Event-sourced market listings (any other service_type) are
        a different chain surface the GPU query never speaks for; deleting
        them here was the auditor's cache-loss repro. For the gpu_market kind
        the chain query IS the authority, however the entry was learned.

        #5262: the iteration set is the announcement baseline UNION the
        cache-resident gpu_market entries. The baseline is the sync's memory
        of what it announced — it does not expire with the serving TTL, so a
        deletion is still detected (and announced) after a sync gap longer
        than offer_cache_ttl_seconds. The cache half keeps #5173's original
        surface: entries that arrived outside the sync (seeded, event-
        learned) were never announced, yet the chain query still speaks for
        them. Entries dropped here leave the baseline (the caller persists
        it), so a re-appearing offer correctly announces as created again.
        """
        deleted_count = 0
        handled: set[str] = set()
        for offer_id in list(baseline):
            if offer_id in seen_ids:
                continue
            handled.add(offer_id)
            baseline.pop(offer_id, None)
            self._cache.delete_offer(offer_id, chain_id)
            self._unindex_offer_for_search(offer_id, chain_id)
            deleted_count += 1
            await self._emit_offer_event("deleted", chain_id, None, offer_id)
        for cached in self._cache.list_offers_by_chain(chain_id):
            if cached.service_type != "gpu_market":
                continue
            if cached.offer_id in seen_ids or cached.offer_id in handled:
                continue
            self._cache.delete_offer(cached.offer_id, chain_id)
            self._unindex_offer_for_search(cached.offer_id, chain_id)
            deleted_count += 1
            await self._emit_offer_event("deleted", chain_id, None, cached.offer_id)
        return deleted_count

    async def _sync_chain_once(self, chain_id: str) -> dict[str, Any]:
        """Sync offers from a single chain.

        Queries the chain's blockchain node for GPU offers, updates the
        OfferCache, and records sync metadata. Uses source-chain-wins
        conflict resolution.
        """
        start_time = datetime.now(UTC)
        entry = self._init_status_entry(chain_id)
        entry.is_syncing = True
        self._cache.mark_syncing(chain_id, True)

        try:
            # Query offers from the blockchain node
            offers = await self._blockchain.query_offers(chain_id=chain_id, limit=500)

            # #5262: the announcement baseline — what this sync has told
            # subscribers about, independent of the serving cache's TTL.
            # Cache entries evaporate after offer_cache_ttl_seconds; syncs
            # are on-demand, so gaps longer than that are normal, and a
            # baseline that evaporates with them re-announces unchanged
            # offers and loses every deletion (the audit's matrix). The
            # baseline is mutated through this pass and persisted once at
            # the end.
            baseline = self._cache.get_sync_baseline(chain_id)

            # Get staleness threshold for this chain
            threshold = settings.offer_per_chain_staleness.get(chain_id, settings.offer_staleness_threshold_seconds)

            now_iso = datetime.now(UTC).isoformat()
            synced_count = 0
            for offer_data in offers:
                offer_id = str(offer_data.get("gpu_id", offer_data.get("id", "")))
                if not offer_id:
                    continue

                # #1567: keys are chain-namespaced — this chain's entry can
                # never collide with another chain's, so the old chainless
                # "source-chain-wins" skip is gone (it would have let chain
                # A's entry suppress chain B's legit offer_id forever).

                mapped = _map_node_gpu_offer(offer_data)
                # #2835: a NaN/Infinity/negative price from a buggy or
                # malicious RPC must never reach the cache — it would crash
                # every sort/filter on offer.price and leak to clients as a
                # real quote. Skip the offer, keep the sync alive.
                try:
                    price = parse_offer_price(
                        mapped["price_raw"]
                    )  # not-money: validation boundary — parses to Decimal, rejects non-finite/negative
                except ValueError:
                    logger.warning(
                        "Skipping offer %s on chain %s: invalid price %r",
                        offer_id,
                        chain_id,
                        mapped["price_raw"],
                    )
                    continue

                synced = SyncedOffer(  # not-money: ratio, threshold or configuration default — not an amount of money
                    offer_id=offer_id,
                    chain_id=chain_id,
                    provider=mapped["provider"],
                    service_type="gpu_market",
                    price=price,
                    quantity=mapped["quantity"],
                    status=_STATUS_ALIASES.get(mapped["status"], mapped["status"]),
                    attributes={
                        k: v
                        for k, v in offer_data.items()
                        if k
                        not in ("gpu_id", "id", "provider", "owner", "price", "capacity", "quantity", "status", "chain_id")
                    },
                    last_synced=now_iso,
                    sync_status=OfferSyncStatus.FRESH.value,
                    sync_confidence=1.0,
                )
                prior_content = baseline.get(offer_id)
                self._cache.set_offer(synced, ttl=settings.offer_cache_ttl_seconds)
                self._index_offer_for_search(synced)
                synced_count += 1
                # #5173: announce what the sync observed — created when the
                # offer is new to subscribers, updated when the content
                # moved. Silent syncs are how subscribers end up offering
                # stale quotes. #5262: the comparison reads the announcement
                # baseline, not cache presence — the serving TTL must not
                # decide what subscribers are told.
                if prior_content is None:
                    await self._emit_offer_event("created", chain_id, synced, offer_id)
                elif _baseline_content_changed(prior_content, synced):
                    await self._emit_offer_event("updated", chain_id, synced, offer_id)
                baseline[offer_id] = {
                    "price": str(synced.price),
                    "quantity": synced.quantity,
                    "status": synced.status,
                }

            # Deletion reconciliation (#1567): an offer the chain no longer
            # reports is gone — drop it instead of letting it linger until
            # TTL. Only safe when the response is known complete: at the page
            # limit the tail may be unseen, so skip reconciliation entirely.
            deleted_count = 0
            if len(offers) < _SYNC_PAGE_LIMIT:
                # Same id extraction as the upsert loop above — an offer the
                # chain still reports must never look absent.
                seen_ids = {str(o.get("gpu_id", o.get("id", ""))) for o in offers}
                seen_ids.discard("")
                deleted_count = await self._reconcile_sync_kind(chain_id, seen_ids, baseline)

            # Persist the announcement baseline exactly once per pass. At
            # the page limit the reconciliation was skipped — the chain
            # tail may be unseen — and the merge falls out free: entries
            # the pass did not see were never dropped from the baseline.
            self._cache.set_sync_baseline(chain_id, baseline)

            # Update sync metadata
            self._cache.set_sync_metadata(
                chain_id,
                {
                    "last_sync": now_iso,
                    "offer_count": synced_count,
                    "staleness_threshold": threshold,
                },
            )

            entry.last_sync = now_iso
            entry.offer_count = synced_count
            entry.stale_count = len(self._cache.get_stale_offers(chain_id))
            entry.error_count = 0
            entry.is_syncing = False

            self._cache.mark_syncing(chain_id, False)

            elapsed = (datetime.now(UTC) - start_time).total_seconds()
            logger.info("Synced %d offers from chain %s in %.2fs", synced_count, chain_id, elapsed)

            return {
                "chain_id": chain_id,
                "synced": synced_count,
                "deleted": deleted_count,
                "last_sync": now_iso,
                "elapsed_seconds": elapsed,
            }

        except _OPS_ERRORS as e:
            entry.is_syncing = False
            entry.error_count += 1
            self._cache.mark_syncing(chain_id, False)
            logger.warning("Sync failed for chain %s: %s", chain_id, e)
            return {
                "chain_id": chain_id,
                "error": str(e),
                "synced": 0,
            }

    async def sync_all_chains(self) -> list[dict[str, Any]]:
        """Sync offers from all registered chains.

        Returns a list of sync results per chain.
        """
        stmt = select(IslandRegistryEntry).where(IslandRegistryEntry.status == "active")
        result = await self.session.execute(stmt)
        chains = list(result.scalars().all())

        if not chains:
            # Fallback: sync the default chain
            return [await self.sync_chain(settings.default_chain_id)]

        results: list[dict[str, Any]] = []
        for chain in chains:
            res = await self.sync_chain(chain.chain_id)
            results.append(res)

        return results

    async def discover_offers(self, request: OfferDiscoveryRequest) -> OfferDiscoveryResult:
        """Discover offers matching the given request.

        Queries the OfferCache with filters. If cached offers are stale,
        triggers an on-demand sync before returning.
        """
        # Check if we need to sync first
        sync_triggered = False
        if request.source_chain:
            stale = self._cache.get_stale_offers(request.source_chain)
            if stale:
                logger.info("Triggering on-demand sync for chain %s (%d stale offers)", request.source_chain, len(stale))
                await self.sync_chain(request.source_chain)
                sync_triggered = True
        else:
            # #1680: unscoped discovery used to return stale offers silently —
            # the sync trigger only fired when source_chain was set. Sync
            # every known chain that has stale offers; single-flight locks
            # make the gathers safe and parallel so one slow chain RPC does
            # not serialize the rest.
            stale_chains = [
                cid
                for cid in self._cache._get_known_chains()
                if self._cache.get_stale_offers(cid)  # noqa: SLF001
            ]
            if stale_chains:
                logger.info("Triggering on-demand sync for %d stale chain(s)", len(stale_chains))
                await asyncio.gather(*(self.sync_chain(cid) for cid in stale_chains))
                sync_triggered = True

        # Get offers from cache
        all_offers: list[SyncedOffer] = []
        if request.source_chain:
            all_offers = self._cache.list_offers_by_chain(request.source_chain)
        else:
            # Get from all known chains
            for chain_id in self._cache._get_known_chains():  # noqa: SLF001
                all_offers.extend(self._cache.list_offers_by_chain(chain_id))

        # Apply filters
        filtered = self._apply_filters(all_offers, request)

        # Deduplicate by (chain_id, offer_id) — post-#1567 two chains can
        # legitimately carry the same offer_id (cache keys are
        # ``offer:{chain_id}:{offer_id}``), so a bare offer_id dedup silently
        # dropped every chain but the first (#1677).
        seen: set[tuple[str, str]] = set()
        deduped: list[SyncedOffer] = []
        for offer in filtered:
            key = (offer.chain_id, offer.offer_id)
            if key not in seen:
                seen.add(key)
                deduped.append(offer)

        # Rank by price (lowest first) then by freshness
        ranked = sorted(deduped, key=lambda o: (o.price, -o.sync_confidence))

        # total_count is the pre-pagination match count (#1419) — reporting
        # the post-limit length tells clients "2 matches" when 50 exist.
        total_count = len(ranked)
        # chains_searched must reflect every matched chain, not just the
        # returned page — compute it before the offset/limit slice.
        chains_searched = sorted({o.chain_id for o in ranked})
        offset = max(0, request.offset)
        if request.limit > 0:
            ranked = ranked[offset : offset + request.limit]
        elif offset:
            ranked = ranked[offset:]

        return OfferDiscoveryResult(
            offers=ranked,
            total_count=total_count,
            chains_searched=chains_searched,
            stale_count=len(self._cache.get_stale_offers()),
            sync_triggered=sync_triggered,
        )

    def get_sync_status(self) -> list[OfferSyncStatusEntry]:
        """Get sync status for all known chains."""
        return list(self._sync_status.values())

    def get_cached_offers(
        self,
        chain_id: str | None = None,
        service_type: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[SyncedOffer]:
        """Get cached offers with optional filters."""
        # Clamp like the router does — a negative limit would slice from the
        # end instead of bounding the read (#1543).
        limit = min(max(int(limit), 1), 500)
        if chain_id:
            offers = self._cache.list_offers_by_chain(chain_id)
        else:
            offers = []
            for cid in self._cache._get_known_chains():  # noqa: SLF001
                offers.extend(self._cache.list_offers_by_chain(cid))

        # Dead offers are hidden unless the caller filters for them
        # explicitly (#1567) — the cache stores whatever the chain reports.
        if not status:
            offers = [o for o in offers if o.status.lower() not in _NON_DISCOVERABLE_OFFER_STATUSES]
        if service_type:
            offers = [o for o in offers if o.service_type == service_type]
        if status:
            offers = [o for o in offers if o.status == status]

        return offers[:limit]

    def _init_status_entry(self, chain_id: str) -> OfferSyncStatusEntry:
        """Initialize or get the sync status entry for a chain.

        LRU-bounded (#1680): entries are evicted oldest-first, skipping any
        chain currently syncing so an in-flight sync never loses its entry.
        """
        entry = self._sync_status.get(chain_id)
        if entry is not None:
            self._sync_status.move_to_end(chain_id)
            return entry
        while len(self._sync_status) >= _MAX_TRACKED_CHAINS:
            evicted = False
            for cid in list(self._sync_status.keys()):
                if len(self._sync_status) < _MAX_TRACKED_CHAINS:
                    break
                if not self._sync_status[cid].is_syncing:
                    del self._sync_status[cid]
                    evicted = True
            if not evicted:
                break
        entry = OfferSyncStatusEntry(
            chain_id=chain_id,
            last_sync="",
            offer_count=0,
            stale_count=0,
            is_syncing=False,
            error_count=0,
        )
        self._sync_status[chain_id] = entry
        return entry

    def _apply_filters(self, offers: list[SyncedOffer], request: OfferDiscoveryRequest) -> list[SyncedOffer]:
        """Apply discovery request filters to a list of offers."""
        # Deactivated/withdrawn offers are cached verbatim from the chain but
        # are never discoverable (#1567).
        filtered = [o for o in offers if o.status.lower() not in _NON_DISCOVERABLE_OFFER_STATUSES]

        if request.service_type:
            filtered = [o for o in filtered if o.service_type == request.service_type]

        if request.min_price is not None:
            filtered = [o for o in filtered if o.price >= request.min_price]

        if request.max_price is not None:
            filtered = [o for o in filtered if o.price <= request.max_price]

        if request.gpu_model:
            filtered = [o for o in filtered if request.gpu_model.lower() in str(o.attributes.get("model", "")).lower()]

        if request.region:
            filtered = [o for o in filtered if request.region.lower() in str(o.attributes.get("region", "")).lower()]

        return filtered
