"""Single owner of block and state sync for a chain node."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, TYPE_CHECKING

import httpx
from sqlalchemy.exc import SQLAlchemyError

if TYPE_CHECKING:
    from aitbc_chain.island_monitor import IslandMonitor

from aitbc.async_tasks import create_task_with_logging
from aitbc.sync import PeerCapability, PeerCapabilityTracker, SyncSourceResolver

from .config import is_block_producer, settings
from .database import init_db, session_scope
from .gossip import TopicSubscription, create_backend, gossip_broker
from .logger import get_logger
from .metrics import metrics_registry, sync_lag_blocks, sync_peer_reachable
from .subscription_client import SubscriptionClient
from .sync import ChainSync
from .sync_block_import import QuorumAppendResult
from .sync_divergence import Divergence, clear_divergence, report_divergence
from .sync_validator import ImportResult

logger = get_logger(__name__)


class SyncMode(StrEnum):
    DISCONNECTED = "disconnected"
    CATCH_UP = "catch_up"
    PUSH = "push"
    SYNCED = "synced"
    STATE_SYNC = "state_sync"
    ERROR = "error"
    SKIPPED = "skipped"


@dataclass
class ChainSyncState:
    chain_id: str
    mode: SyncMode = SyncMode.DISCONNECTED
    chain_sync: ChainSync | None = None
    last_local_height: int = -1
    last_remote_height: int = -1
    last_push_at: float = 0.0
    last_bulk_at: float = 0.0
    last_state_sync_at: float = 0.0
    bulk_task: asyncio.Task | None = None
    bulk_backoff_until: float = 0.0
    bulk_error_count: int = 0
    gossip_sub: TopicSubscription | None = None
    error_count: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _drop_sync_lag(chain_id: str) -> None:
    """Remove the lag child series for a chain whose remote height is unknown.

    A stale value kept on the gauge would look current to SyncLagHigh and to
    anyone reading the metric; an absent series is honestly "no reading".
    """
    try:
        sync_lag_blocks.remove(chain_id)
    except KeyError:
        pass


class SyncManager:
    """Owns all block and state sync for one or more chains.

    Runs in its own process or can be embedded in aitbc-blockchain-node.
    When embedded it does not take over the node's gossip_broker lifecycle
    and does not start a separate database initialisation path.
    """

    def __init__(
        self,
        chains: list[str] | None = None,
        node_id: str | None = None,
        proposer_id: str | None = None,
        production_chains: list[str] | None = None,
        use_gossip: bool | None = None,
        use_subscription: bool | None = None,
        own_gossip: bool = False,
        skip_init_db: bool = False,
    ) -> None:
        self._chains = chains or self._resolve_chains()
        self._node_id = node_id or settings.proposer_id or settings.p2p_node_id or "unknown"
        self._proposer_id = proposer_id or settings.proposer_id or ""
        self._island_monitor: IslandMonitor | None = self._build_island_monitor()
        self._hub_id_lower = (settings.island_hub_proposer_id or "").lower()
        self._production_chains = set(production_chains or self._resolve_production_chains())
        self._use_gossip = use_gossip if use_gossip is not None else getattr(settings, "sync_manager_use_gossip", True)
        self._use_subscription = (
            use_subscription if use_subscription is not None else getattr(settings, "sync_manager_use_subscription", True)
        )
        self._own_gossip = own_gossip
        self._skip_init_db = skip_init_db
        self._source_resolver = SyncSourceResolver(
            sync_sources=settings.chain_sync_sources,
            default_url=settings.default_peer_rpc_url,
        )
        self._peer_tracker = PeerCapabilityTracker(max_peers=getattr(settings, "sync_peer_tracker_max_peers", 256))
        self._chain_states: dict[str, ChainSyncState] = {}
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []
        self._subscription_clients: list[SubscriptionClient] = []
        self._gossip_started = False

        # Block-level deduplication so multiple push paths (gossip and
        # subscription) cannot import the same block twice.
        self._dedup_ttl = getattr(settings, "sync_manager_block_dedup_ttl", 300.0)
        self._dedup_max_size = getattr(settings, "sync_manager_block_dedup_max_size", 10000)
        self._seen_blocks: OrderedDict[tuple[str, str], float] = OrderedDict()

        # Rejection/divergence counters that outlive a single ChainSync call.
        self._rejection_counts: dict[str, int] = {}
        self._consecutive_divergence: dict[str, int] = {}

    @staticmethod
    def _build_island_monitor() -> IslandMonitor | None:
        from aitbc_chain.island_monitor import build_monitor_from_settings

        return build_monitor_from_settings()

    def island_health(self) -> dict[str, Any]:
        if self._island_monitor is None:
            return {"degraded": "monitor-off", "hub_silence_seconds": None, "gossip_silence_seconds": None}
        return self._island_monitor.health()

    def _feed_island_monitor(self, block_data: dict) -> None:
        """Post-import observation feed. Detection-only: a monitor fault
        must never change import behaviour."""
        if self._island_monitor is None:
            return
        try:
            self._island_monitor.on_gossip_block(
                proposer_is_hub=(block_data.get("proposer") or "").lower() == self._hub_id_lower
            )
            self._island_monitor.tick(int(block_data.get("height") or 0))
        # island monitor must not break sync
        except Exception as e:  # noqa: BLE001
            logger.debug("island monitor gossip-block hook failed: %s", type(e).__name__)

    @staticmethod
    def _resolve_chains() -> list[str]:
        chains = [c.strip() for c in settings.supported_chains.split(",") if c.strip()]
        if not chains and settings.chain_id:
            chains = [settings.chain_id]
        return chains

    @staticmethod
    def _resolve_production_chains() -> list[str]:
        """Return the list of chains this node is configured to produce blocks for."""
        chains_str = getattr(settings, "block_production_chains", "")
        if not chains_str:
            return []
        return [c.strip() for c in chains_str.split(",") if c.strip()]

    def get_sync_status(self, chain_id: str) -> dict[str, Any]:
        state = self._chain_states.get(chain_id)
        if not state:
            return {"chain_id": chain_id, "mode": "unknown"}
        return {
            "chain_id": chain_id,
            "mode": state.mode,
            "local_height": state.last_local_height,
            "remote_height": state.last_remote_height,
            "gap": max(0, state.last_remote_height - state.last_local_height),
            "last_push_seconds_ago": time.time() - state.last_push_at if state.last_push_at else None,
        }

    async def start(self) -> None:
        logger.info("Starting SyncManager", extra={"chains": self._chains, "node_id": self._node_id})

        if self._own_gossip:
            backend = create_backend(
                settings.gossip_backend,
                broadcast_url=settings.gossip_broadcast_url,
                websocket_url=settings.gossip_websocket_url,
                mesh_peer_urls=settings.mesh_peer_url_list(),
            )
            await gossip_broker.set_backend(backend)
            self._gossip_started = True

        for chain_id in self._chains:
            self._register_static_peers(chain_id)

        for chain_id in self._chains:
            state = ChainSyncState(chain_id=chain_id)
            self._chain_states[chain_id] = state
            if not self._skip_init_db:
                init_db(chain_id)
            state.chain_sync = ChainSync(
                session_factory=lambda cid=chain_id: session_scope(cid),
                chain_id=chain_id,
                validate_signatures=settings.sync_validate_signatures,
                batch_size=settings.min_bulk_sync_batch_size,
                poll_interval=settings.periodic_sync_interval,
            )
            task = create_task_with_logging(
                self._chain_loop(chain_id),
                name=f"sync_manager_chain_{chain_id}",
            )
            self._tasks.append(task)

    async def stop(self) -> None:
        logger.info("Stopping SyncManager")
        # asyncio.Event.set() is synchronous
        self._stop_event.set()  # ratchet: unawaited-async
        for client in self._subscription_clients:
            try:
                await client.stop()
            # shutdown step must not abort remaining clients
            except Exception as e:  # noqa: BLE001
                logger.warning("Error stopping subscription client: %s", e)
        for state in self._chain_states.values():
            if state.bulk_task and not state.bulk_task.done():
                state.bulk_task.cancel()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._own_gossip:
            await gossip_broker.shutdown()

    def register_sync_peer(
        self,
        chain_id: str,
        peer_id: str,
        rpc_url: str,
        block_range: tuple[int, int],
        has_state: bool = True,
    ) -> None:
        """Register a peer with the ChainSync for a given chain."""
        state = self._chain_states.get(chain_id)
        if state and state.chain_sync:
            state.chain_sync.register_sync_peer(peer_id, rpc_url, block_range, has_state)
        self._peer_tracker.register_peer(
            PeerCapability(peer_id=peer_id, rpc_url=rpc_url, block_range=block_range, has_state=has_state)
        )

    def unregister_sync_peer(self, peer_id: str, chain_id: str | None = None) -> None:
        """Drop a peer from the capability trackers (disconnect path, #3859).

        Always clears the manager-level tracker; clears the per-chain
        ChainSync tracker for ``chain_id`` when given, else for every chain.
        """
        self._peer_tracker.remove_peer(peer_id)
        if chain_id in self._chain_states:
            states = [self._chain_states[chain_id]]
        else:
            states = list(self._chain_states.values())
        for state in states:
            if state.chain_sync:
                state.chain_sync.remove_sync_peer(peer_id)

    async def force_catch_up(self, chain_id: str) -> None:
        state = self._chain_states.get(chain_id)
        if state:
            state.mode = SyncMode.CATCH_UP

    def pull_from_peer(self, chain_id: str, source_url: str) -> bool:
        """Kick off a bulk pull from an explicit peer URL.

        Used by the proposal freshness gate, which learns of an ahead peer
        that may not be the configured sync source — the star topology around
        CHAIN_SYNC_SOURCES leaves a follower with nothing to pull from when
        the default source is down. Returns True when a pull was started; a
        pull already in flight (any source) suppresses a duplicate.
        """
        state = self._chain_states.get(chain_id)
        if not state or not state.chain_sync:
            return False
        if state.bulk_task and not state.bulk_task.done():
            return False
        state.bulk_task = create_task_with_logging(
            self._bulk_pull(chain_id, source_url),
            name=f"sync_manager_peer_pull_{chain_id}",
        )
        return True

    def pull_in_flight(self, chain_id: str) -> bool:
        """True while a bulk pull — ours or the periodic one — is running."""
        state = self._chain_states.get(chain_id)
        return bool(state and state.bulk_task and not state.bulk_task.done())

    def pull_rate_limited(self, chain_id: str, source_url: str) -> bool:
        """True when the most recent bulk pull from this source was skipped
        by our own rate limiter (#5021) — the peer never had a chance to
        serve a block, so an unmoved head afterwards must not be blamed on
        it. Unknown chains and missing sync state answer False: the blame
        logic then behaves exactly as before."""
        state = self._chain_states.get(chain_id)
        if not state or not state.chain_sync:
            return False
        try:
            return bool(state.chain_sync.bulk_pull_rate_limited(source_url))
        # probe failure must not rewrite blame semantics — answer conservatively
        except Exception:  # noqa: BLE001
            return False

    def _register_static_peers(self, chain_id: str) -> None:
        extra = getattr(settings, "sync_parallel_peers", "")
        if not extra:
            return
        for entry in extra.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry and not entry.startswith("http"):
                cid, url = entry.split(":", 1)
                cid, url = cid.strip(), url.strip()
            else:
                cid, url = chain_id, entry
            if cid != chain_id:
                continue
            if not url.startswith("http"):
                url = f"http://{url}"
            self.register_sync_peer(
                chain_id=chain_id,
                peer_id=url,
                rpc_url=url,
                block_range=(0, 2**31 - 1),
                has_state=True,
            )
            logger.info("Registered parallel sync peer", extra={"chain_id": chain_id, "peer": url})

    def _should_sync_remote(self, chain_id: str, source_url: str | None) -> bool:
        """Do not pull a chain from the default peer if we produce it locally."""
        if not source_url:
            return False
        if not self._source_resolver.is_fallback_source(chain_id):
            return True
        if (
            chain_id in self._production_chains
            and settings.blockchain_mode == "hub"
            and not settings.multi_validator_consensus_enabled
        ):
            logger.info(
                "Skipping sync for locally-produced chain %s (no remote source configured)",
                chain_id,
            )
            return False
        return True

    def _should_skip_block(self, chain_id: str, block_data: dict[str, Any]) -> bool:
        """Skip blocks this node produced itself."""
        if settings.blockchain_mode != "hub":
            return False
        if block_data.get("proposer") != self._proposer_id:
            return False
        if chain_id in self._production_chains:
            return True
        return False

    def _prune_seen_blocks(self) -> None:
        now = time.monotonic()
        expired: list[tuple[str, str]] = []
        for key, ts in self._seen_blocks.items():
            if now - ts > self._dedup_ttl:
                expired.append(key)
            else:
                break
        for key in expired:
            del self._seen_blocks[key]
        while len(self._seen_blocks) > self._dedup_max_size:
            self._seen_blocks.popitem(last=False)

    def _block_hash(self, block_data: dict[str, Any]) -> str:
        if isinstance(block_data, dict) and "hash" in block_data:
            return str(block_data["hash"])
        payload = json.dumps(block_data, sort_keys=True, default=str)
        return "0x" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _block_content_key(self, chain_id: str, block_data: dict[str, Any]) -> tuple[str, str]:
        """Dedup-memory key bound to the exact message body, not just the
        declared hash. #5308: a corrupted copy of a block keeps the honest
        hash in its header, and keying on that hash let one raced-in broken
        copy poison the memory so the honest fan-out dropped as "already
        imported" for the whole TTL. The fingerprint covers every byte of
        the body — the honest block is a different body and must be
        adjudicated, while the exact same copy again still dedups."""
        payload = json.dumps(block_data, sort_keys=True, default=str)
        fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return (chain_id, fingerprint)

    async def handle_block(
        self,
        chain_id: str,
        block_data: dict[str, Any],
        source: str = "gossip",
    ) -> ImportResult:
        """Import a block through a deduplication layer.

        This is the single entry point for all block push paths (gossip,
        subscription, or future transports).
        """
        rejected = self._validate_block_message(chain_id, block_data, source)
        if rejected is not None:
            return rejected

        block_hash = self._block_hash(block_data)
        state = self._chain_states.get(chain_id)
        if not state or not state.chain_sync:
            return ImportResult(
                accepted=False,
                height=block_data.get("height", -1),
                block_hash=block_hash,
                reason="Chain not managed by SyncManager",
            )
        return await self._import_block_deduped(state, state.chain_sync, chain_id, block_data, block_hash, source)

    def _validate_block_message(
        self,
        chain_id: str,
        block_data: dict[str, Any],
        source: str,
    ) -> ImportResult | None:
        """Reject malformed or self-produced block messages before import.

        Returns the rejection ImportResult, or None when the message is a
        block this node should attempt to import.
        """
        if not isinstance(block_data, dict) or "height" not in block_data or "proposer" not in block_data:
            logger.debug(
                "Ignoring non-block message in handle_block",
                extra={
                    "source": source,
                    "chain_id": chain_id,
                    "keys": list(block_data.keys())[:10] if isinstance(block_data, dict) else None,
                },
            )
            return ImportResult(
                accepted=False,
                height=-1,
                block_hash="",
                reason="Not a block message",
            )
        # height must be an int: import_block does arithmetic on it
        # (``height - our_height``), and a string/None from a malformed peer
        # message would raise TypeError instead of producing an ImportResult.
        if not isinstance(block_data["height"], int) or isinstance(block_data["height"], bool):
            logger.debug(
                "Ignoring block message with non-integer height",
                extra={"source": source, "chain_id": chain_id, "height": block_data.get("height")},
            )
            return ImportResult(
                accepted=False,
                height=-1,
                block_hash="",
                reason="Not a block message",
            )
        if self._should_skip_block(chain_id, block_data):
            logger.debug(
                "Skipping self-proposed block %s from %s",
                block_data.get("height"),
                source,
            )
            return ImportResult(
                accepted=False,
                height=block_data.get("height", -1),
                block_hash=block_data.get("hash", ""),
                reason="Self-proposed block",
            )
        return None

    async def _import_block_deduped(
        self,
        state: ChainSyncState,
        chain_sync: ChainSync,
        chain_id: str,
        block_data: dict[str, Any],
        block_hash: str,
        source: str,
    ) -> ImportResult:
        """Run the dedup check and import_block under the chain state lock."""
        async with state.lock:
            self._prune_seen_blocks()
            key = self._block_content_key(chain_id, block_data)
            now = time.monotonic()
            if key in self._seen_blocks and now - self._seen_blocks[key] <= self._dedup_ttl:
                logger.debug(
                    "Block already imported (dedup)",
                    extra={"chain_id": chain_id, "height": block_data.get("height"), "hash": block_hash, "source": source},
                )
                return ImportResult(
                    accepted=False,
                    height=block_data.get("height", -1),
                    block_hash=block_hash,
                    reason="Block already imported (dedup)",
                )

            # #1290: import_block is synchronous sqlite work (validation,
            # state-root check, transaction apply). Run it on a worker thread
            # like the bridge finalizer — inline it stalled the event loop for
            # the whole busy_timeout under write-lock contention (node1,
            # #1290: keepalive timeouts + dropped bridge header batches).
            result = await asyncio.to_thread(
                chain_sync.import_block,
                block_data,
                transactions=block_data.get("transactions"),
                skip_state_root_validation=not settings.sync_state_root_validation_enabled,
            )
            if self._island_monitor is not None and result.accepted:
                self._feed_island_monitor(block_data)

            # Cache the block hash for accepted results and for permanent rejection
            # reasons, so that the same block delivered over multiple transports
            # (gossip + subscription) does not produce duplicate import attempts.
            # Transient reasons (gaps, divergence, state-root mismatches) must not be
            # cached because the block can become valid after catch-up / state sync.
            if result.accepted or not self._is_transient_rejection(result):
                self._seen_blocks[key] = now

            if result.accepted:
                return self._handle_block_accepted(state, chain_id, block_data, block_hash, source, result)

            await self._handle_block_rejection(state, chain_sync, chain_id, block_data, block_hash, source, result)
            return result

    async def append_quorum_candidate(self, chain_id: str, envelope: dict[str, Any]) -> QuorumAppendResult:
        """#4999: run a strict quorum-candidate recovery append under the chain lock.

        Serialized through the same per-chain lock as ordinary imports so the
        tip position the append checks cannot move underneath it. No dedup
        cache and no gossip/peer ingress handling — a transient rejection
        must never be cached against a later retry of the exact envelope.

        Cancellation safety: the lock-holding coroutine runs as its own task
        behind ``asyncio.shield`` — if the caller is cancelled mid-append the
        lock stays held until the in-flight sqlite work finishes instead of
        releasing around a still-running append, and the task's eventual
        exception is collected so it cannot surface as an unretrieved-task
        warning.
        """
        state = self._chain_states.get(chain_id)
        if state is None or state.chain_sync is None:
            return QuorumAppendResult(status="held", reason=f"no chain sync state for {chain_id}")
        chain_sync = state.chain_sync

        async def _locked_append() -> QuorumAppendResult:
            async with state.lock:
                return await asyncio.to_thread(chain_sync.append_quorum_candidate, envelope)

        task = asyncio.ensure_future(_locked_append())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:

            def _collect(done: asyncio.Task) -> None:
                if done.cancelled():
                    return
                exc = done.exception()
                if exc is not None:
                    logger.error(
                        "quorum candidate append task failed after caller cancellation: %s: %s",
                        type(exc).__name__,
                        exc,
                    )

            task.add_done_callback(_collect)
            raise

    @staticmethod
    def _is_transient_rejection(result: ImportResult) -> bool:
        return (
            result.transient
            or "Gap detected" in result.reason
            or result.diverged
            or "state root" in result.reason.lower()
            or "stale" in result.reason.lower()
        )

    def _handle_block_accepted(
        self,
        state: ChainSyncState,
        chain_id: str,
        block_data: dict[str, Any],
        block_hash: str,
        source: str,
        result: ImportResult,
    ) -> ImportResult:
        """Update chain state, divergence counters, metrics, and logging for an accepted import."""
        state.last_push_at = time.time()
        state.last_local_height = block_data.get("height", state.last_local_height)
        if state.mode in (SyncMode.CATCH_UP, SyncMode.ERROR):
            state.mode = SyncMode.PUSH
        self._reset_rejection_counts(chain_id)
        self._consecutive_divergence.pop(chain_id, None)
        clear_divergence(chain_id)
        logger.info(
            "Block imported via %s sync",
            source,
            extra={
                "chain_id": chain_id,
                "height": block_data.get("height"),
                "hash": block_hash,
                "source": source,
            },
        )
        if source == "subscription":
            metrics_registry.increment("subscription_blocks_received_total")
        metrics_registry.increment("sync_manager_blocks_received_total")
        return result

    async def _handle_block_rejection(
        self,
        state: ChainSyncState,
        chain_sync: ChainSync,
        chain_id: str,
        block_data: dict[str, Any],
        block_hash: str,
        source: str,
        result: ImportResult,
    ) -> None:
        """Log a rejected import and run the gap/divergence/state-root follow-ups."""
        logger.debug(
            "Block not accepted via %s (height=%s): %s",
            source,
            block_data.get("height"),
            result.reason,
            extra={"chain_id": chain_id, "hash": block_hash, "source": source, "reason": result.reason},
        )

        if "Gap detected" in result.reason:
            state.mode = SyncMode.CATCH_UP
            await self._maybe_force_bulk(chain_id)
        elif result.diverged:
            await self._handle_divergent_block(chain_sync, chain_id, block_data, block_hash)
        else:
            self._consecutive_divergence.pop(chain_id, None)
            await self._handle_state_root_rejection(chain_sync, chain_id, result)

    async def _handle_divergent_block(
        self,
        chain_sync: ChainSync,
        chain_id: str,
        block_data: dict[str, Any],
        block_hash: str,
    ) -> None:
        """Track consecutive divergences and report once the threshold is hit."""
        self._consecutive_divergence[chain_id] = self._consecutive_divergence.get(chain_id, 0) + 1
        threshold = getattr(settings, "divergence_after_rejections", 3)
        if self._consecutive_divergence[chain_id] >= threshold:
            div = chain_sync.detect_divergence(
                self._source_resolver.get_sync_source(chain_id) or "",
                block_data.get("height", -1),
                block_hash,
            )
            if div is not None:
                report_divergence(chain_id, div)

    async def _handle_state_root_rejection(
        self,
        chain_sync: ChainSync,
        chain_id: str,
        result: ImportResult,
    ) -> None:
        """Force a bulk pull when state-root rejections hit the auto-resync threshold."""
        if not self._is_state_root_rejection(result.reason):
            return
        rejection_count = chain_sync._rejection_counts.get(chain_id, 0)
        threshold = settings.auto_resync_after_rejections
        if rejection_count >= threshold and settings.auto_resync_enabled:
            logger.warning(
                "State root rejection threshold reached (%s/%s) for chain %s, forcing catch-up",
                rejection_count,
                threshold,
                chain_id,
            )
            await self._maybe_force_bulk(chain_id)

    @staticmethod
    def _is_state_root_rejection(reason: str) -> bool:
        return "state root" in reason.lower()

    def _reset_rejection_counts(self, chain_id: str) -> None:
        state = self._chain_states.get(chain_id)
        if state and state.chain_sync:
            state.chain_sync._reset_rejection_counter(chain_id)

    async def _maybe_force_bulk(self, chain_id: str) -> None:
        """Start a bulk pull for chain_id if one is not already running."""
        state = self._chain_states.get(chain_id)
        if not state or not state.chain_sync:
            return

        source_url = self._source_resolver.get_sync_source(chain_id)
        if not self._should_sync_remote(chain_id, source_url):
            return
        if not source_url:
            return

        if state.bulk_task and not state.bulk_task.done():
            return

        state.bulk_task = create_task_with_logging(
            self._bulk_pull(chain_id, source_url),
            name=f"sync_manager_bulk_{chain_id}",
        )

    async def _chain_loop(self, chain_id: str) -> None:
        state = self._chain_states[chain_id]

        if self._use_gossip:
            state.gossip_sub = await gossip_broker.subscribe(f"blocks.{chain_id}")
            gossip_task = create_task_with_logging(
                self._gossip_consumer(chain_id),
                name=f"sync_manager_gossip_{chain_id}",
            )
            self._tasks.append(gossip_task)

        if self._use_subscription:
            source_url = self._source_resolver.get_sync_source(chain_id)
            if source_url and self._should_sync_remote(chain_id, source_url):
                client = SubscriptionClient(
                    source_url,
                    self._node_id,
                    chain_id,
                    on_block=block_data_callback(self, chain_id),
                )
                self._subscription_clients.append(client)
                sub_task = create_task_with_logging(
                    client.start(),
                    name=f"sync_manager_subscription_{chain_id}",
                )
                self._tasks.append(sub_task)

        while not self._stop_event.is_set():
            interval = getattr(settings, "sync_manager_poll_interval", 5.0)
            try:
                interval = await self._tick(chain_id)
                state.error_count = 0
            except asyncio.CancelledError:
                break
            # per-chain sync loop must survive any tick failure
            except Exception as e:  # noqa: BLE001
                logger.error("Sync loop error for %s: %s", chain_id, e)
                state.error_count += 1
                state.mode = SyncMode.ERROR
                interval = min(30, 2**state.error_count)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _gossip_consumer(self, chain_id: str) -> None:
        state = self._chain_states[chain_id]
        if not state.gossip_sub:
            return
        try:
            while not self._stop_event.is_set():
                try:
                    block_data = await asyncio.wait_for(state.gossip_sub.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                try:
                    await self._process_gossip_message(chain_id, block_data)
                except asyncio.CancelledError:
                    raise
                # per-message isolation: one bad gossip block must be dropped, not kill the consumer
                except Exception as e:  # noqa: BLE001
                    logger.warning("Dropping malformed gossip block message on %s: %s", chain_id, e)
        except asyncio.CancelledError:
            pass
        finally:
            if state.gossip_sub:
                # TopicSubscription.close() is synchronous
                state.gossip_sub.close()  # ratchet: unawaited-async

    async def _process_gossip_message(self, chain_id: str, block_data: Any) -> None:
        if isinstance(block_data, str):
            block_data = json.loads(block_data)
        if not isinstance(block_data, dict):
            logger.warning("Unexpected gossip message type", extra={"type": type(block_data)})
            return
        if "height" not in block_data or "proposer" not in block_data:
            logger.debug(
                "Skipping non-block gossip message",
                extra={
                    "keys": list(block_data.keys())[:10],
                    "source": "gossip",
                    "chain_id": chain_id,
                },
            )
            return
        await self.handle_block(chain_id, block_data, source="gossip")

    async def _poll_bulk_task(self, state: ChainSyncState, chain_id: str, poll: float) -> float | None:
        """Poll an in-flight bulk pull once.

        Returns the interval the tick should sleep for, or None when no bulk
        task is running and the tick should continue to the remote-head check.
        """
        if not (state.bulk_task and not state.bulk_task.done()):
            return None
        try:
            done, _ = await asyncio.wait({state.bulk_task}, timeout=0.1)
            if not done:
                return poll
            imported = state.bulk_task.result()
            state.last_bulk_at = time.time()
            state.bulk_task = None
            state.bulk_backoff_until = 0.0
            state.bulk_error_count = 0
            logger.info("Bulk pull completed", extra={"chain_id": chain_id, "imported": imported})
            state.error_count = 0
        # bulk task may fail with any sync/import error; backoff handles it
        except Exception as e:  # noqa: BLE001
            logger.error("Bulk pull failed for %s: %s", chain_id, e)
            state.bulk_task = None
            state.bulk_error_count += 1
            state.bulk_backoff_until = time.time() + min(60, 2**state.bulk_error_count)
            return min(poll, state.bulk_backoff_until - time.time())
        return poll

    async def _fetch_remote_head(
        self,
        state: ChainSyncState,
        chain_sync: ChainSync,
        chain_id: str,
        source_url: str,
    ) -> tuple[Divergence | None, int] | None:
        """Read the peer head once, marking the peer unreachable on failure.

        Returns ``(head_divergence, remote_height)`` on success; ``None``
        after recording DISCONNECTED state — the caller then returns the
        normal poll interval.
        """
        try:
            head_divergence, remote_height = await chain_sync.peer_head_divergence(source_url)
            state.last_remote_height = remote_height
        except (httpx.HTTPError, SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning("Failed to get remote head for %s: %s", chain_id, e)
            state.mode = SyncMode.DISCONNECTED
            state.last_remote_height = -1
            # prometheus Gauge.set() is synchronous
            sync_peer_reachable.labels(chain_id=chain_id).set(0.0)  # ratchet: unawaited-async
            _drop_sync_lag(chain_id)
            return None

        if remote_height < 0:
            # peer_head_divergence maps every fetch failure to (None, -1), so a
            # dead peer arrives here, not in the except branch. -1 is "unknown",
            # not a height: publishing gap = max(0, -1 - local) = 0 would read as
            # perfectly synced on a blind node, and the state-sync range below
            # would be called with to_height=-1.
            logger.warning("Remote head unknown for %s via %s; peer unreachable", chain_id, source_url)
            state.mode = SyncMode.DISCONNECTED
            # prometheus Gauge.set() is synchronous
            sync_peer_reachable.labels(chain_id=chain_id).set(0.0)  # ratchet: unawaited-async
            _drop_sync_lag(chain_id)
            return None

        return head_divergence, remote_height

    async def _maybe_state_sync(
        self,
        chain_sync: ChainSync,
        state: ChainSyncState,
        chain_id: str,
        source_url: str,
        gap: int,
    ) -> None:
        """Run follower state sync when due; never on block producers."""
        # Block producers never run follower state sync — their account state
        # is the product of applying blocks (incident 27207). The mixin guard
        # is the backstop.
        if is_block_producer():
            logger.debug("State sync skipped: node produces blocks", extra={"chain_id": chain_id})
            return
        if not (
            gap <= getattr(settings, "state_sync_max_gap", 10)
            and state.mode == SyncMode.SYNCED
            and time.time() - state.last_state_sync_at > getattr(settings, "sync_manager_state_sync_interval", 300)
        ):
            return
        state.mode = SyncMode.STATE_SYNC
        state.last_state_sync_at = time.time()
        try:
            # When the node is fully caught up, delta sync would otherwise be
            # called with from_height == to_height, which the source endpoint
            # rejects as an invalid zero-block range. Ask for the diff of the
            # last block instead (to_height - 1 -> to_height) so the state sync
            # actually validates the head instead of falling back to a full sync.
            if state.last_local_height == state.last_remote_height and state.last_remote_height > 0:
                delta_from = state.last_remote_height - 1
                delta_to = state.last_remote_height
            else:
                delta_from = state.last_local_height
                delta_to = state.last_remote_height
            await chain_sync.delta_sync_from(source_url, delta_from, delta_to)
        # state sync spans deep consensus/DB surface; failure must not kill the chain loop
        except Exception as e:  # noqa: BLE001
            logger.warning("State sync failed for %s: %s", chain_id, e)
        state.mode = SyncMode.SYNCED

    async def _tick(self, chain_id: str) -> float:
        state = self._chain_states[chain_id]
        chain_sync = state.chain_sync
        if chain_sync is None:
            return getattr(settings, "sync_manager_poll_interval", 5.0)

        poll = getattr(settings, "sync_manager_poll_interval", 5.0)

        if time.time() < state.bulk_backoff_until:
            return min(poll, state.bulk_backoff_until - time.time())

        bulk_interval = await self._poll_bulk_task(state, chain_id, poll)
        if bulk_interval is not None:
            return bulk_interval

        source_url = self._source_resolver.get_sync_source(chain_id)
        if not source_url or not self._should_sync_remote(chain_id, source_url):
            state.mode = (
                SyncMode.SKIPPED
                if source_url and not self._should_sync_remote(chain_id, source_url)
                else SyncMode.DISCONNECTED
            )
            return poll

        head = await self._fetch_remote_head(state, chain_sync, chain_id, source_url)
        if head is None:
            return poll
        head_divergence, remote_height = head
        # prometheus Gauge.set() is synchronous

        sync_peer_reachable.labels(chain_id=chain_id).set(1.0)  # ratchet: unawaited-async

        state.last_local_height = chain_sync.get_local_height()
        gap = max(0, state.last_remote_height - state.last_local_height)
        # prometheus Gauge.set() is synchronous
        sync_lag_blocks.labels(chain_id=chain_id).set(float(gap))  # ratchet: unawaited-async

        # Equal heights with different head hashes: a symmetric fork (e.g. the
        # isolated proposer rejoining). The bulk path's fork resolver records
        # the divergence and defers a full tie one round before reorging, so
        # run it rather than sitting SYNCED on a divergent head.
        diverged_at_head = head_divergence is not None and remote_height == state.last_local_height

        if gap > getattr(settings, "auto_sync_threshold", 10) or state.mode == SyncMode.CATCH_UP or diverged_at_head:
            state.mode = SyncMode.CATCH_UP
            state.bulk_task = create_task_with_logging(
                self._bulk_pull(chain_id, source_url),
                name=f"sync_manager_bulk_{chain_id}",
            )
            return poll

        state.mode = SyncMode.SYNCED if gap == 0 else SyncMode.PUSH

        await self._maybe_state_sync(chain_sync, state, chain_id, source_url, gap)

        if gap == 0:
            return getattr(settings, "sync_manager_synced_poll_interval", 30.0)
        return poll

    async def _bulk_pull(self, chain_id: str, source_url: str) -> int:
        state = self._chain_states[chain_id]
        if not state.chain_sync:
            return 0

        state.chain_sync.register_sync_peer(
            source_url,
            source_url,
            (0, 2**31 - 1),
            has_state=True,
        )

        logger.info("Starting bulk pull", extra={"chain_id": chain_id, "source": source_url})
        imported = await state.chain_sync.bulk_import_from(source_url)
        if self._island_monitor is not None:
            try:
                self._island_monitor.on_hub_observation()
            # island monitor must not break sync
            except Exception as e:  # noqa: BLE001
                logger.debug("island monitor observation hook failed: %s", type(e).__name__)
        return imported


def block_data_callback(manager: SyncManager, chain_id: str) -> Any:
    """Build a callback the SubscriptionClient can call when a block arrives."""
    from functools import partial

    return partial(manager.handle_block, chain_id, source="subscription")
