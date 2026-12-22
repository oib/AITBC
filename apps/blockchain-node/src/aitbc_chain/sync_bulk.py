"""Chain bulk sync strategies (sequential and parallel)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

import httpx
from sqlalchemy import text
from sqlmodel import Session, select

from .base_models import Block
from .base_models import Transaction as ChainTransaction
from .config import settings
from .logger import get_logger
from .metrics import metrics_registry
from .rpc.blocks import _clamp_block_range
from .sync_peer_http import PeerResponseTooLarge, get_json_bounded
from .state.block_deltas import (
    invalidate_account_caches,
    reconcile_orphaned_transactions,
    requeue_orphaned_transactions,
    revert_losing_segment,
)
from .sync_base import SyncBase
from .sync_divergence import clear_divergence, report_divergence

logger = get_logger(__name__)


class BulkSyncSourceError(RuntimeError):
    """The bulk-sync source could not be reached or used (strict mode).

    Raised only when ``bulk_import_from`` runs with ``strict=True`` — the
    one-shot ``sync_cli`` path — so an operator invocation can exit
    non-zero instead of printing a false "completed". The daemon's
    periodic sync keeps the swallow-and-retry behaviour.
    """


class BulkSyncMixin(SyncBase):
    """Fetch and import blocks in bulk from remote peers."""

    # Protocol base declares the attributes the concrete ChainSync sets.
    _last_bulk_sync_time: int
    _orphan_reconcile_pending: list[dict[str, Any]]
    _bulk_rate_limited_sources: set[str]

    async def close(self) -> None:
        """Close HTTP client."""
        await self._client.aclose()

    def _calculate_dynamic_batch_size(self, gap_size: int) -> int:
        """Calculate dynamic batch size based on gap size.

        Strategy (#3873 — batches are memory-bound, not throughput-bound):
        - Initial sync gaps (>10,000): Large batches (<= initial_sync_max_batch_size, default 100)
        - Large gaps (1,000-10,000): Accelerated batches (<= large_gap_max_batch_size, default 200)
        - Medium gaps (500-1,000): Standard batches (<= max_bulk_sync_batch_size, default 200)
        - Small gaps (<500): Precision batches (20-100)
        """
        min_batch = getattr(settings, "min_bulk_sync_batch_size", 20)
        max_batch = getattr(settings, "max_bulk_sync_batch_size", 200)
        initial_sync_threshold = getattr(settings, "initial_sync_threshold", 10000)
        initial_sync_max_batch = getattr(settings, "initial_sync_max_batch_size", 100)
        large_gap_threshold = getattr(settings, "large_gap_threshold", 1000)
        large_gap_max_batch = getattr(settings, "large_gap_max_batch_size", 200)
        if gap_size > initial_sync_threshold:
            return min(gap_size, initial_sync_max_batch)
        elif gap_size > large_gap_threshold:
            return min(200 + (gap_size - large_gap_threshold) // 10, large_gap_max_batch)
        elif gap_size > 500:
            return min(100 + (gap_size - 500) // 5, max_batch)
        elif gap_size > 100:
            return min(50 + (gap_size - 100) // 4, 100)
        else:
            return min(min_batch + gap_size // 2, 50)

    def _get_adaptive_poll_interval(self, gap_size: int) -> float:
        """Get adaptive polling interval based on sync mode.

        Strategy:
        - Initial sync gaps (>10,000): Fast polling (2s) for maximum throughput
        - Large gaps (1,000-10,000): Moderate polling (3s)
        - Medium gaps (500-1,000): Standard polling (5s)
        - Small gaps (<500): Steady-state polling (5s)
        """
        initial_sync_threshold = getattr(settings, "initial_sync_threshold", 10000)
        initial_sync_poll_interval = getattr(settings, "initial_sync_poll_interval", 2.0)
        large_gap_threshold = getattr(settings, "large_gap_threshold", 1000)
        large_gap_poll_interval = getattr(settings, "large_gap_poll_interval", 3.0)
        if gap_size > initial_sync_threshold:
            return initial_sync_poll_interval
        elif gap_size > large_gap_threshold:
            return large_gap_poll_interval
        else:
            return self._poll_interval

    def _get_adaptive_bulk_sync_interval(self, gap_size: int) -> int:
        """Get adaptive bulk sync interval based on sync mode.

        Strategy:
        - Initial sync gaps (>10,000): Frequent bulk sync (10s) for maximum throughput
        - Large gaps (1,000-10,000): Moderate bulk sync (30s)
        - Medium gaps (500-1,000): Standard bulk sync (60s)
        - Small gaps (<500): Steady-state bulk sync (60s)
        """
        initial_sync_threshold = getattr(settings, "initial_sync_threshold", 10000)
        initial_sync_bulk_interval = getattr(settings, "initial_sync_bulk_interval", 10)
        large_gap_threshold = getattr(settings, "large_gap_threshold", 1000)
        large_gap_bulk_interval = getattr(settings, "large_gap_bulk_interval", 30)
        if gap_size > initial_sync_threshold:
            return initial_sync_bulk_interval
        elif gap_size > large_gap_threshold:
            return large_gap_bulk_interval
        else:
            return self._min_bulk_sync_interval

    def _get_sync_mode(self, gap_size: int) -> str:
        """Determine current sync mode based on gap size."""
        initial_sync_threshold = getattr(settings, "initial_sync_threshold", 10000)
        large_gap_threshold = getattr(settings, "large_gap_threshold", 1000)
        if gap_size > initial_sync_threshold:
            return "initial_sync"
        elif gap_size > large_gap_threshold:
            return "large_gap"
        elif gap_size > 500:
            return "medium_gap"
        else:
            return "steady_state"

    async def fetch_blocks_range(self, start: int, end: int, source_url: str) -> list[dict[str, Any]]:
        """Fetch a range of blocks from a source RPC."""
        clamped = _clamp_block_range(start, end, settings.blocks_range_max_span)
        if clamped is None:
            return []
        start, end = clamped
        try:
            data = await get_json_bounded(
                self._client,
                f"{source_url}/rpc/blocks-range",
                {"start": start, "end": end, "chain_id": self._chain_id},
                settings.sync_blocks_range_response_max_bytes,
            )
            if isinstance(data, list):
                return data
            elif isinstance(data, dict) and "blocks" in data:
                return data["blocks"]  # type: ignore[no-any-return]
            else:
                logger.error("Unexpected blocks-range response from %s: %s", source_url, data)
                return []
        except PeerResponseTooLarge as e:
            logger.error(
                "Failed to fetch blocks range %d-%d from %s: %s",
                start,
                end,
                source_url,
                e,
            )
            return []
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError) as e:
            # F-5b: put the error in the message so the journal formatter
            # renders it — the default JournalFormatter only renders
            # record.getMessage(), not the extra dict.
            logger.error(
                "Failed to fetch blocks range %d-%d from %s: %s",
                start,
                end,
                source_url,
                e,
            )
            return []

    def _normalize_bulk_source_url(self, source_url: str) -> str | None:
        """Normalize the source URL and reject empty values.

        Returns the normalized URL, or None when the source is unusable
        (the error is already logged in that case).
        """
        if source_url and not source_url.startswith(("http://", "https://")):
            source_url = f"http://{source_url}"
            self._logger.info("Added http:// prefix to source URL: %s", source_url)
        if not source_url:
            self._logger.error("Source URL is empty or None")
            return None
        return source_url

    def _local_head_height(self) -> int:
        """Return the local chain head height (-1 on an empty chain)."""
        with self._session_factory() as session:
            local_head = session.exec(
                select(Block).where(Block.chain_id == self._chain_id).order_by(text("height DESC")).limit(1)
            ).first()
            local_height = local_head.height if local_head else -1
        logger.info(
            "Bulk sync local head: chain_id=%s, height=%s, hash=%s",
            self._chain_id,
            local_height,
            local_head.hash if local_head else None,
        )
        return local_height

    async def _fetch_remote_head(self, source_url: str) -> tuple[int, str] | None:
        """Fetch the remote head (height, hash); None on failure."""
        try:
            resp = await self._client.get(f"{source_url}/rpc/head", params={"chain_id": self._chain_id})
            resp.raise_for_status()
            remote_head = resp.json()
            remote_height = remote_head.get("height", -1)
            remote_hash = remote_head.get("hash", "")
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as e:
            logger.error("Failed to fetch remote head", extra={"source_url": source_url, "error": str(e)})
            return None
        return remote_height, remote_hash

    async def _handle_not_ahead(
        self,
        source_url: str,
        local_height: int,
        remote_height: int,
        remote_hash: str,
        _reorg_attempted: bool,
        strict: bool = False,
    ) -> int | None:
        """Handle the peer-not-ahead case (divergence or already up to date).

        Returns the number of blocks imported (0 when stopping), or None
        when the peer is ahead and the bulk import should proceed.
        """
        if remote_height > local_height:
            return None
        # Not necessarily up to date: a follower whose peer was reset to genesis is *ahead* of
        # that peer on a chain the peer no longer has. Heights alone cannot tell the two apart,
        # so compare the hash we hold at the peer's head height (V23-90).
        divergence = self.detect_divergence(source_url, remote_height, remote_hash)
        if divergence is not None:
            # Equal-height conflict: run the resolver so a full
            # proposer/length tie defers explicitly (and a peer branch
            # heavier by proposer count reorgs now) instead of only
            # reporting. remote < local keeps the old report-only path —
            # a behind peer never justifies touching our chain.
            if remote_height == local_height and not _reorg_attempted:
                if await self._resolve_fork_with_peer(source_url, local_height, remote_height):
                    self._last_bulk_sync_time = 0
                    try:
                        return await self.bulk_import_from(source_url, _reorg_attempted=True, strict=strict)
                    finally:
                        self._reconcile_pending_orphans()
            report_divergence(self._chain_id, divergence)
            return 0
        clear_divergence(self._chain_id)
        logger.info("Already up to date", extra={"local_height": local_height, "remote_height": remote_height})
        return 0

    def _bulk_sync_rate_limited(self, adaptive_bulk_interval: int, sync_mode: str, current_time: float) -> bool:
        """Return True (and log) when the last bulk sync is too recent."""
        time_since_last_sync = current_time - self._last_bulk_sync_time
        if time_since_last_sync < adaptive_bulk_interval:
            logger.warning(
                "Bulk sync rate limited",
                extra={
                    "time_since_last_sync": time_since_last_sync,
                    "min_interval": adaptive_bulk_interval,
                    "sync_mode": sync_mode,
                },
            )
            return True
        return False

    def bulk_pull_rate_limited(self, source_url: str) -> bool:
        """True when the most recent bulk pull from this source was skipped
        by this node's own rate limiter — i.e. the pull never ran and the
        peer had no chance to help (#5021)."""
        key = self._normalize_bulk_source_url(source_url) or source_url
        return key in self._bulk_rate_limited_sources

    async def _import_first_bulk_block(
        self,
        source_url: str,
        start_height: int,
        local_height: int,
        remote_height: int,
        _reorg_attempted: bool,
        strict: bool = False,
    ) -> int | None:
        """Import and validate the first block of the gap.

        Returns None when the block was accepted and the bulk pull may
        continue, or the value the caller should return (the recursive
        reorg retry result, or 0 on rejection/empty response).
        """
        # Validate the first block before committing to a bulk pull. A peer whose
        # next block does not build on our head is divergent; importing it in a
        # batch would extend the wrong chain (V23-90).
        first_batch = await self.fetch_blocks_range(start_height, start_height, source_url)
        if not first_batch:
            logger.warning(
                "Source returned no first block for bulk sync", extra={"height": start_height, "source_url": source_url}
            )
            return 0
        first_block = first_batch[0]
        result = self.import_block(
            first_block,
            transactions=first_block.get("transactions"),
            skip_state_root_validation=False,
        )
        if result.accepted:
            return None
        metrics_registry.increment("sync_bulk_source_rejected_total")
        if result.diverged:
            # Deterministic fork choice: walk back to the common ancestor,
            # compare both sides' children by (round, hash), and — when the
            # peer's branch wins and our losing segment is provably empty —
            # remove it so this pull can continue from the fork point.
            # Previously this only reported and stalled forever (V23-90).
            if not _reorg_attempted and await self._resolve_fork_with_peer(source_url, local_height, remote_height):
                self._last_bulk_sync_time = 0  # a reorg is not rate-limited catch-up
                try:
                    return await self.bulk_import_from(source_url, _reorg_attempted=True, strict=strict)
                finally:
                    self._reconcile_pending_orphans()
            div = self.detect_divergence(source_url, local_height, first_block.get("parent_hash", ""))
            if div:
                report_divergence(self._chain_id, div)
        return 0

    @staticmethod
    def _raise_source_error_if_strict(strict: bool, error: BulkSyncSourceError) -> None:
        """Raise ``error`` in strict mode; no-op in the daemon's lenient mode.

        Kept as a helper so ``bulk_import_from`` stays under the complexity
        ratchet — the strict/lenient choice is one decision, not two inline
        branches per failure site.
        """
        if strict:
            raise error

    async def bulk_import_from(self, source_url: str, _reorg_attempted: bool = False, *, strict: bool = False) -> int:
        """Import blocks from a remote source via RPC.

        ``strict`` is for one-shot operator invocations (``sync_cli``):
        failures to even reach the source raise :class:`BulkSyncSourceError`
        instead of silently returning 0, so the caller can exit non-zero.
        """
        self._logger.info("Starting bulk import from source: %s", source_url)
        normalized_url = self._normalize_bulk_source_url(source_url)
        if normalized_url is None:
            self._raise_source_error_if_strict(strict, BulkSyncSourceError(f"bulk sync source is unusable: {source_url!r}"))
            return 0
        source_url = normalized_url
        local_height = self._local_head_height()
        remote = await self._fetch_remote_head(source_url)
        if remote is None:
            self._raise_source_error_if_strict(
                strict, BulkSyncSourceError(f"bulk sync could not fetch remote head from {source_url}")
            )
            return 0
        remote_height, remote_hash = remote
        # Register/update peer capability for parallel sync
        peer_id = source_url  # In v0.6.2, peer_id IS the URL
        self.register_sync_peer(peer_id, source_url, (0, remote_height), has_state=True)
        handled = await self._handle_not_ahead(source_url, local_height, remote_height, remote_hash, _reorg_attempted, strict)
        if handled is not None:
            return handled
        gap_size = remote_height - local_height
        sync_mode = self._get_sync_mode(gap_size)
        dynamic_batch_size = self._calculate_dynamic_batch_size(gap_size)
        adaptive_bulk_interval = self._get_adaptive_bulk_sync_interval(gap_size)
        adaptive_poll_interval = self._get_adaptive_poll_interval(gap_size)
        current_time = time.time()
        if self._bulk_sync_rate_limited(adaptive_bulk_interval, sync_mode, current_time):
            # #5021: record the skip — the peer never got to serve a single
            # block, so whoever kicked this pull (the proposal freshness
            # gate) must not read the unmoved head as the peer being useless.
            self._bulk_rate_limited_sources.add(source_url)
            return 0
        # The pull is really attempted: the source has had its fair chance,
        # whatever the import itself does next.
        self._bulk_rate_limited_sources.discard(source_url)
        logger.info(
            "Starting bulk import",
            extra={
                "local_height": local_height,
                "remote_height": remote_height,
                "gap_size": gap_size,
                "batch_size": dynamic_batch_size,
                "sync_mode": sync_mode,
                "bulk_interval": adaptive_bulk_interval,
                "poll_interval": adaptive_poll_interval,
            },
        )
        metrics_registry.set_gauge(f"sync_mode_{sync_mode}", 1.0)
        metrics_registry.set_gauge("sync_gap_size", float(gap_size))
        metrics_registry.set_gauge("sync_batch_size", float(dynamic_batch_size))
        # Check if parallel sync is enabled
        # F-5c: parallel sync is disabled by design, not dormant code.
        # The gate requires sync_parallel_enabled=True AND >1 registered peer.
        # In v0.6.2 only one peer (the source_url) is registered, so the
        # parallel path is never taken. Multi-peer support comes when island
        # managers provide peer lists (planned for a future release).
        use_parallel = getattr(settings, "sync_parallel_enabled", False) and len(self._peer_tracker.get_all_peers()) > 1
        start_height = local_height + 1

        first_block_result = await self._import_first_bulk_block(
            source_url, start_height, local_height, remote_height, _reorg_attempted, strict
        )
        if first_block_result is not None:
            return first_block_result

        imported = 1
        if start_height < remote_height:
            if use_parallel:
                imported += await self._parallel_bulk_import(
                    start_height + 1, remote_height, source_url, dynamic_batch_size, adaptive_poll_interval
                )
            else:
                imported += await self._sequential_bulk_import(
                    start_height + 1, remote_height, source_url, dynamic_batch_size, adaptive_poll_interval
                )
        logger.info(
            "Bulk import completed", extra={"imported": imported, "final_height": remote_height, "sync_mode": sync_mode}
        )
        sync_duration = time.time() - current_time
        metrics_registry.observe("sync_bulk_duration_seconds", sync_duration)
        if imported > 0:
            sync_rate = imported / sync_duration
            metrics_registry.observe("sync_blocks_per_second", sync_rate)
        metrics_registry.set_gauge("sync_chain_height", float(remote_height))
        self._last_bulk_sync_time = int(current_time)
        return imported

    async def _resolve_fork_with_peer(self, source_url: str, local_height: int, remote_height: int) -> bool:
        """Resolve a divergent pull deterministically against one peer.

        Walks back from our head, comparing the peer's block hash at each
        height, to the common ancestor. The competing segments are then
        compared by *branch weight*, in order:

        1. number of distinct proposers in the segment (a lone node's branch
           shows one; the majority's shows up to all-but-one of the set);
        2. segment length;
        3. on a full tie, defer the decision for one round window — the
           reconnected side's freshness gate stops it proposing while the
           majority keeps producing, so the next comparison is decided by
           length; ``(round, hash)`` settles the tie only if the branches are
           still equal after the window (e.g. a symmetric partition).

        Every quantity is derivable from headers, so every node picks the same
        branch — including a node that spent a partition building alone, whose
          round-1 child must NOT outrank a majority segment built at round ≥2.

        Before our rows are touched, every fetched block of the peer's segment
        is validated for signature, timestamp sanity, and the proposer
        schedule for the round its timestamp claims — a peer segment that
        fails validation is rejected, never adopted. When the peer's branch
        wins, the losing segment is undone: provably-empty blocks are simply
        deleted, non-empty ones are reverted through the per-block delta
        journal (``state.block_deltas``) and their transactions requeued to
        the mempool. The revert verifies the recomputed state root against
        the common ancestor's recorded root; a journal gap or mismatch
        escalates to an operator divergence report instead of committing a
        wrong revert.

        Returns True only when our losing segment was removed.
        """
        found = await self._find_fork_ancestor(source_url, local_height, remote_height)
        if found is None:
            return False
        ancestor_height, peer_seg = found

        orphaned: list[dict[str, Any]] = []
        with self._session_factory() as session:
            ancestor = session.exec(
                select(Block).where(Block.chain_id == self._chain_id).where(Block.height == ancestor_height)
            ).first()
            parent_ts = ancestor.timestamp if ancestor else None
            our_segment = session.exec(
                select(Block)
                .where(Block.chain_id == self._chain_id)
                .where(Block.height > ancestor_height)
                .where(Block.height <= local_height)
            ).all()
            if not our_segment:
                return False  # nothing of ours beyond the ancestor — not our fork

            peer_ts_map = self._validate_peer_fork_segment(session, peer_seg, ancestor, source_url)
            if peer_ts_map is None:
                return False
            # Read every ORM attribute the post-commit log needs now — the
            # reorg below deletes our_segment rows and expires the session,
            # so touching b.proposer after the with-block would detach.
            fork_h = ancestor_height + 1
            peer_proposers = {str(peer_seg[fh].get("proposer")) for fh in peer_seg}
            our_proposers = {str(b.proposer) for b in our_segment}
            peer_len = len(peer_seg)
            # The peer's branch length is the number of fetched-and-validated
            # blocks past the ancestor — not remote_height minus the ancestor,
            # which would let an inflated head claim outrun every real branch.
            our_len = local_height - ancestor_height
            if not self._peer_branch_wins(
                source_url, ancestor_height, local_height, parent_ts, our_segment, peer_seg, peer_ts_map
            ):
                return False
            applied = self._apply_peer_branch_reorg(session, source_url, ancestor_height, our_segment, peer_seg, ancestor)
            if applied is None:
                return False
            orphaned = applied
        metrics_registry.increment("sync_fork_choice_remote_wins_total")
        metrics_registry.increment("sync_reorgs_total")
        metrics_registry.observe("sync_reorg_depth", float(len(our_segment)))
        self._logger.warning(
            "Fork resolved against %s: peer branch wins at height %s (proposers %s vs our %s, "
            "length %s vs %s) — removed %s blocks, restarting pull at the fork point",
            source_url,
            fork_h,
            len(peer_proposers),
            len(our_proposers),
            peer_len,
            our_len,
            len(our_segment),
        )
        if orphaned:
            failed = requeue_orphaned_transactions(self._chain_id, orphaned)
            self._logger.warning(
                "Requeued %s of %s orphaned transactions into the mempool",
                len(orphaned) - len(failed),
                len(orphaned),
            )
            # The winning branch is fetched by the caller's resumed pull —
            # "lost" and domain-row marking are only decidable after that
            # import lands, so the rejected payloads wait in the pending list.
            self._orphan_reconcile_pending.extend(failed)
        return True

    async def _find_fork_ancestor(
        self, source_url: str, local_height: int, remote_height: int
    ) -> tuple[int, dict[int, dict[str, Any]]] | None:
        """Locate the common ancestor with the peer and collect its segment.

        Walks back from our head comparing the peer's block hash at each
        height, then fetches the rest of the peer's segment beyond our head.
        Returns ``(ancestor_height, peer_seg)`` on success, or None when the
        fork cannot be walked (peer data missing, no common ancestor within
        the reorg window, or an empty peer segment — the no-ancestor case is
        already logged here).
        """
        ancestor_height: int | None = None
        peer_seg: dict[int, dict[str, Any]] = {}
        with self._session_factory() as session:
            ours_by_height = {
                b.height: b
                for b in session.exec(
                    select(Block)
                    .where(Block.chain_id == self._chain_id)
                    .where(Block.height <= local_height)
                    .where(Block.height > local_height - self._max_reorg_depth)
                ).all()
            }
        h = local_height
        while h >= 0:
            ours = ours_by_height.get(h)
            if ours is None:
                break  # older than the reorg window — too deep to auto-resolve
            fetched = await self.fetch_blocks_range(h, h, source_url)
            peer_block = fetched[0] if fetched else None
            if peer_block is None:
                return None  # cannot decide without peer data
            if peer_block.get("hash") == ours.hash:
                ancestor_height = h
                break
            peer_seg[h] = peer_block
            h -= 1
        if ancestor_height is None or not peer_seg:
            self._logger.error(
                "Fork resolution failed: no common ancestor with %s within %s blocks of height %s",
                source_url,
                self._max_reorg_depth,
                local_height,
            )
            return None

        # Fetch the rest of the peer's segment beyond our head so the distinct
        # proposer count sees more than the overlap. Capped at max_reorg_depth
        # blocks past the ancestor — the peer's claimed head height only bounds
        # the fetch; the branch length below is derived from the blocks actually
        # returned and validated, never from the claim.
        fetch_to = min(remote_height, ancestor_height + self._max_reorg_depth)
        for fh in range(local_height + 1, fetch_to + 1):
            fetched = await self.fetch_blocks_range(fh, fh, source_url)
            if not fetched:
                break  # compare on the contiguous prefix we could fetch
            peer_seg[fh] = fetched[0]
        return ancestor_height, peer_seg

    def _validate_peer_fork_segment(
        self,
        session: Session,
        peer_seg: dict[int, dict[str, Any]],
        ancestor: Block | None,
        source_url: str,
    ) -> dict[int, Any] | None:
        """Validate every fetched peer-segment block before our rows are touched.

        Returns the per-height parent timestamps used for fork-choice keys,
        or None when any block fails validation (each refusal is already
        logged and counted here).
        """
        # Parent timestamps chain through the peer's own segment —
        # exactly what a reimport would face. So do parent hashes: a
        # "segment" whose blocks do not link parent→child back to the
        # common ancestor is a spliced bundle of headers, not a branch,
        # and must never win a reorg no matter what it claims.
        peer_ts_map: dict[int, Any] = {}
        seg_parent_ts = ancestor.timestamp if ancestor else None
        expected_parent_hash = ancestor.hash if ancestor else None
        for fh in sorted(peer_seg):
            bd = peer_seg[fh]
            if bd.get("height") != fh:
                self._logger.warning(
                    "Peer %s returned mismatched height in fork segment (%s vs %s) — refusing to reorg",
                    source_url,
                    bd.get("height"),
                    fh,
                )
                return None
            if expected_parent_hash is None or bd.get("parent_hash") != expected_parent_hash:
                self._logger.warning(
                    "Peer %s fork segment is unlinked at height %s (parent_hash %s, expected %s) — "
                    "refusing to reorg onto a spliced segment",
                    source_url,
                    fh,
                    bd.get("parent_hash"),
                    expected_parent_hash,
                )
                metrics_registry.increment("sync_fork_invalid_rival_total")
                return None
            if self._validate_signatures:
                sig_ok, sig_reason = self._validator.validate_block_signature(bd)
                if not sig_ok:
                    self._logger.warning(
                        "Peer fork block at height %s failed signature validation (%s) — refusing to reorg",
                        fh,
                        sig_reason,
                    )
                    metrics_registry.increment("sync_fork_invalid_rival_total")
                    return None
            invalid, seg_parent_ts = self._validate_rival_header(session, bd, seg_parent_ts)
            if invalid:
                self._logger.warning("Peer fork block at height %s failed validation (%s) — refusing to reorg", fh, invalid)
                metrics_registry.increment("sync_fork_invalid_rival_total")
                return None
            peer_ts_map[fh] = seg_parent_ts
            expected_parent_hash = str(bd.get("hash") or "")
        return peer_ts_map

    def _peer_branch_wins(
        self,
        source_url: str,
        ancestor_height: int,
        local_height: int,
        parent_ts: Any,
        our_segment: Sequence[Block],
        peer_seg: dict[int, dict[str, Any]],
        peer_ts_map: dict[int, Any],
    ) -> bool:
        """Decide the fork by branch weight; True only when the peer's branch wins.

        Compares distinct proposer counts, then segment length, then — on a
        full tie that survives the deferral window — the ``(round, hash)``
        fork-choice keys. Every refusal path (still-deferred tie, local win)
        is logged and counted here.
        """
        fork_h = ancestor_height + 1
        our_child = next(b for b in our_segment if b.height == fork_h)
        peer_child = peer_seg[fork_h]
        our_proposers = {str(b.proposer) for b in our_segment}
        peer_proposers = {str(peer_seg[fh].get("proposer")) for fh in peer_seg}
        our_len = local_height - ancestor_height
        # The peer's branch length is the number of fetched-and-validated
        # blocks past the ancestor — not remote_height minus the ancestor,
        # which would let an inflated head claim outrun every real branch.
        peer_len = len(peer_seg)
        our_key = self._fork_choice_key(our_child.timestamp, parent_ts, our_child.hash)
        their_key = self._fork_choice_key(peer_ts_map[fork_h], parent_ts, str(peer_child.get("hash", "")))
        metrics_registry.increment("sync_fork_choice_compared_total")

        peer_wins = len(peer_proposers) > len(our_proposers) or (
            len(peer_proposers) == len(our_proposers) and peer_len > our_len
        )
        if not peer_wins and len(peer_proposers) == len(our_proposers) and peer_len == our_len:
            # Full tie: a lone node's round-1 child would win this key
            # comparison against the majority's later-round block, so wait
            # one round window instead — a branch that grows during it
            # wins by length above. Only a tie that survives the window
            # (a genuinely symmetric split) falls to (round, hash).
            if self._fork_tie_still_deferred(
                source_url, ancestor_height, fork_h, our_len, peer_len, len(our_proposers), len(peer_proposers)
            ):
                return False
            peer_wins = their_key < our_key
        self._deferred_forks.pop(ancestor_height, None)
        if not peer_wins:
            metrics_registry.increment("sync_fork_choice_local_wins_total")
            self._logger.warning(
                "Fork resolved against %s: our branch wins at height %s (proposers %s vs %s, "
                "length %s vs %s, key %s vs %s) — the peer is on the losing branch",
                source_url,
                fork_h,
                len(our_proposers),
                len(peer_proposers),
                our_len,
                peer_len,
                our_key,
                their_key,
            )
            return False
        return True

    def _fork_tie_still_deferred(
        self,
        source_url: str,
        ancestor_height: int,
        fork_h: int,
        our_len: int,
        peer_len: int,
        our_proposer_count: int,
        peer_proposer_count: int,
    ) -> bool:
        """Handle a full fork-choice tie: defer one round window, then compare keys.

        Returns True while the decision is still deferred (the caller must
        not reorg); False once the window has expired and the ``(round,
        hash)`` keys should decide.
        """
        deadline = self._deferred_forks.get(ancestor_height)
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return False
        if deadline is None:
            window = getattr(settings, "consensus_proposer_round_seconds", 60)
            self._deferred_forks: dict[int, float] = {a: d for a, d in self._deferred_forks.items() if d > now}
            self._deferred_forks[ancestor_height] = now + window
            metrics_registry.increment("sync_fork_choice_deferred_total")
            self._logger.warning(
                "Fork tie at height %s vs %s (proposers %s vs %s, length %s vs %s) — "
                "deferring reorg for one %ss round window; a growing branch wins by length",
                fork_h,
                source_url,
                our_proposer_count,
                peer_proposer_count,
                our_len,
                peer_len,
                window,
            )
        return True

    def _apply_peer_branch_reorg(
        self,
        session: Session,
        source_url: str,
        ancestor_height: int,
        our_segment: Sequence[Block],
        peer_seg: dict[int, dict[str, Any]],
        ancestor: Block | None,
    ) -> list[dict[str, Any]] | None:
        """Apply a peer-branch-wins decision: depth check, probe, then undo.

        Returns the orphaned transactions on success, or None when the reorg
        was refused (metric and log already emitted — the caller keeps its
        segment).
        """
        fork_h = ancestor_height + 1
        our_proposers = {str(b.proposer) for b in our_segment}
        peer_proposers = {str(peer_seg[fh].get("proposer")) for fh in peer_seg}
        if len(our_segment) > self._max_reorg_depth:
            metrics_registry.increment("sync_fork_reorg_unsafe_total")
            self._logger.error(
                "Peer branch wins at height %s (proposers %s vs %s) but our losing segment (%s "
                "blocks) exceeds max reorg depth — operator resync required",
                fork_h,
                len(peer_proposers),
                len(our_proposers),
                len(our_segment),
            )
            return None
        if getattr(settings, "sync_fork_apply_probe_enabled", False):
            verdict = self._probe_peer_segment(session, list(our_segment), ancestor, [peer_seg[fh] for fh in sorted(peer_seg)])
            if verdict != "ok":
                metrics_registry.increment(f"sync_fork_probe_{verdict}_total")
                self._logger.warning(
                    "Fork probe %s for peer segment at height %s from %s — keeping our segment",
                    verdict,
                    fork_h,
                    source_url,
                )
                return None
            metrics_registry.increment("sync_fork_probe_ok_total")
        return self._remove_losing_segment(session, ancestor_height, our_segment, peer_seg, ancestor)

    def _remove_losing_segment(
        self,
        session: Session,
        ancestor_height: int,
        our_segment: Sequence[Block],
        peer_seg: dict[int, dict[str, Any]],
        ancestor: Block | None,
    ) -> list[dict[str, Any]] | None:
        """Undo our losing fork segment and commit.

        Provably-empty blocks are simply deleted; non-empty ones are reverted
        through the per-block delta journal (``state.block_deltas``) and
        their transactions returned as orphans. Returns None when undo was
        impossible — missing journal or state-root mismatch — in which case
        nothing is committed and the caller escalates.
        """
        fork_h = ancestor_height + 1
        our_proposers = {str(b.proposer) for b in our_segment}
        peer_proposers = {str(peer_seg[fh].get("proposer")) for fh in peer_seg}
        orphaned: list[dict[str, Any]] = []
        segment_empty = self._blocks_provably_empty(session, list(our_segment))
        # Operator kill-switch: undo is on by default (the journal is
        # proven by the ancestor root + side-table digests + the
        # differential suite); SYNC_FORK_UNDO_ENABLED=false restores
        # escalate-only behaviour.
        if not segment_empty and not settings.sync_fork_undo_enabled:
            metrics_registry.increment("sync_fork_reorg_unsafe_total")
            self._logger.error(
                "Peer branch wins at height %s (proposers %s vs %s) but our losing segment (%s "
                "blocks) is not provably empty — operator resync required",
                fork_h,
                len(peer_proposers),
                len(our_proposers),
                len(our_segment),
            )
            return None
        reverted_accounts: set[str] = set()
        if not segment_empty:
            # Non-empty losing segment: undo its state changes via the
            # per-block delta journal instead of refusing the reorg. None
            # means undo was impossible — do not commit, escalate.
            reverted = revert_losing_segment(
                session,
                self._chain_id,
                list(our_segment),
                ancestor,
                self._blocks_provably_empty,
                reverted_accounts=reverted_accounts,
            )
            if reverted is None:
                metrics_registry.increment("sync_fork_reorg_unsafe_total")
                self._logger.error(
                    "Peer branch wins at height %s (proposers %s vs %s) but our losing segment "
                    "(%s blocks) could not be reverted — missing journal or state-root "
                    "mismatch; operator resync required",
                    fork_h,
                    len(peer_proposers),
                    len(our_proposers),
                    len(our_segment),
                )
                return None
            orphaned = reverted
            metrics_registry.increment("sync_fork_reorg_undone_total")
        else:
            for old_block in our_segment:
                for tx in session.exec(
                    select(ChainTransaction)
                    .where(ChainTransaction.chain_id == self._chain_id)
                    .where(ChainTransaction.block_height == old_block.height)
                ).all():
                    # sync sqlmodel Session
                    session.delete(tx)  # ratchet: unawaited-async
                # sync sqlmodel Session
                session.delete(old_block)  # ratchet: unawaited-async
        # sync sqlmodel Session
        session.commit()  # ratchet: unawaited-async
        # The DB now holds pre-fork balances but Redis may still serve the
        # reverted values for the cache TTL — drop both key forms for every
        # account the journal touched. Provably-empty segments restore no
        # account rows, so reverted_accounts is empty there anyway.
        if reverted_accounts:
            invalidate_account_caches(self._chain_id, reverted_accounts)
        return orphaned

    def _reconcile_pending_orphans(self) -> None:
        """Classify requeue-rejected orphans now that the winning branch is
        imported — the deferred counterpart of the push path's inline call."""
        pending, self._orphan_reconcile_pending = self._orphan_reconcile_pending, []
        if pending:
            reconcile_orphaned_transactions(self._chain_id, pending, self._session_factory)

    async def _sequential_bulk_import(
        self, start_height: int, end_height: int, source_url: str, batch_size: int, poll_interval: float
    ) -> int:
        """Fetch blocks sequentially from a single peer (existing path)."""
        imported = 0
        current = start_height
        while current <= end_height:
            batch_end = min(current + batch_size - 1, end_height)
            batch = await self.fetch_blocks_range(current, batch_end, source_url)
            if not batch:
                logger.warning("No blocks returned for range", extra={"start": current, "end": batch_end})
                break
            for block_data in batch:
                result = self.import_block(
                    block_data,
                    transactions=block_data.get("transactions"),
                    skip_state_root_validation=not settings.sync_state_root_validation_enabled,
                )
                if result.accepted:
                    imported += 1
                    logger.info(
                        "Block imported via pull sync",
                        extra={
                            "height": block_data.get("height"),
                            "hash": block_data.get("hash"),
                            "sync_mode": "pull",
                            "progress": f"{imported}/{end_height - start_height + 1}",
                        },
                    )
                else:
                    logger.warning(
                        "Block import failed during bulk at height %s: %s",
                        block_data.get("height"),
                        result.reason,
                        extra={"height": block_data.get("height"), "reason": result.reason},
                    )
                    return imported
            current = batch_end + 1
            await asyncio.sleep(poll_interval)
        return imported

    async def _parallel_bulk_import(
        self, start_height: int, end_height: int, source_url: str, batch_size: int, poll_interval: float
    ) -> int:
        """Fetch blocks in parallel from multiple peers."""
        max_peers = getattr(settings, "sync_parallel_max_peers", 4)
        timeout = getattr(settings, "sync_parallel_timeout", 30.0)

        # Select peers for the range
        assignments = self._peer_tracker.select_peers_for_range(start_height, end_height, max_peers=max_peers)
        if not assignments:
            # No peers available, fall back to sequential
            return await self._sequential_bulk_import(start_height, end_height, source_url, batch_size, poll_interval)

        self._logger.info("Parallel sync: %d peers for range %d-%d", len(assignments), start_height, end_height)

        # Fetch from each peer in parallel
        async def fetch_from_peer(peer_id: str, sub_range: tuple[int, int]) -> list[dict[str, Any]]:
            try:
                # In v0.6.2, peer_id IS the URL
                blocks = await asyncio.wait_for(
                    self.fetch_blocks_range(sub_range[0], sub_range[1], peer_id),
                    timeout=timeout,
                )
                self._peer_tracker.record_success(peer_id, len(blocks))
                return blocks
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                self._logger.warning("Peer %s failed: %s", peer_id, e)
                self._peer_tracker.record_failure(peer_id, str(e))
                return []

        results = await asyncio.gather(*[fetch_from_peer(pid, sr) for pid, sr in assignments])

        unique_blocks = self._merge_parallel_block_results(results)
        if unique_blocks is None:
            # Conflicting hashes at one height — fall back to sequential
            return await self._sequential_bulk_import(start_height, end_height, source_url, batch_size, poll_interval)

        return self._import_merged_parallel_blocks(unique_blocks)

    def _merge_parallel_block_results(self, results: list[list[dict[str, Any]]]) -> list[dict[str, Any]] | None:
        """Merge per-peer fetch results into one deduplicated block list.

        Concatenates, sorts by height, deduplicates by hash (keeping the
        first occurrence), then checks for conflicts (same height, different
        hash). Returns the unique block list, or None on conflict — the
        warning is already logged here.
        """
        # Merge results: concatenate, sort by height, deduplicate by hash
        all_blocks: list[dict[str, Any]] = []
        for blocks in results:
            all_blocks.extend(blocks)
        all_blocks.sort(key=lambda b: b.get("height", 0))

        # Deduplicate by hash (keep first occurrence)
        seen_hashes: set[str] = set()
        unique_blocks: list[dict[str, Any]] = []
        for block in all_blocks:
            h = block.get("hash", "")
            if h and h not in seen_hashes:
                seen_hashes.add(h)
                unique_blocks.append(block)

        # Check for conflicts (same height, different hash)
        height_map: dict[int, str] = {}
        conflicts: list[int] = []
        for block in unique_blocks:
            h = block.get("height", -1)
            hash_val = block.get("hash", "")
            if h in height_map and height_map[h] != hash_val:
                conflicts.append(h)
            else:
                height_map[h] = hash_val

        if conflicts:
            self._logger.warning("Block conflicts at heights %s, falling back to sequential", conflicts)
            return None
        return unique_blocks

    def _import_merged_parallel_blocks(self, unique_blocks: list[dict[str, Any]]) -> int:
        """Import the merged block list, stopping at the first rejection."""
        imported = 0
        for block_data in unique_blocks:
            result = self.import_block(
                block_data,
                transactions=block_data.get("transactions"),
                skip_state_root_validation=not settings.sync_state_root_validation_enabled,
            )
            if result.accepted:
                imported += 1
            else:
                self._logger.warning("Block import failed at height %s: %s", block_data.get("height"), result.reason)
                return imported

        return imported
