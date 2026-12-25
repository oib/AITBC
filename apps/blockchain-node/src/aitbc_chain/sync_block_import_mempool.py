"""Mempool eviction and import-rejection persistence for ``BlockImportMixin`` (#1860).

Split out of ``aitbc_chain.sync_block_import`` (#1860): the methods are
byte-identical moves onto a mixin that ``BlockImportMixin`` inherits, so
every ``self._…`` call resolves exactly as before. Import
``aitbc_chain.sync_block_import`` first (it wires these mixins in); this
module is not meant to be imported directly.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from .cross_chain import bridge_lock_guard
from .base_models import Transaction as ChainTransaction
from .logger import get_logger
from .metrics import metrics_registry
from .sync_base import SyncBase


logger = get_logger("aitbc_chain.sync_block_import")


class ImportMempoolMixin(SyncBase):
    """Post-commit mempool eviction and rejected-transaction persistence."""

    def _evict_included_from_mempool(self, transactions: list[dict[str, Any]]) -> None:
        """Drop just-included transactions from the local mempool.

        Only proposers drain the mempool (poa.py); on followers a confirmed
        transaction would sit there until size-cap eviction, evicting real
        pending txs ahead of dead ones. ``tx_hash`` is always populated by the
        normalization loop above. Best-effort: a mempool failure must never
        turn into a block-import failure.
        """
        try:
            from .mempool import get_mempool, _tx_slot_key

            mempool = get_mempool()
            evicted = 0
            for tx in transactions:
                tx_hash = tx.get("tx_hash")
                if tx_hash and mempool.remove(tx_hash, self._chain_id):
                    evicted += 1
                # A sealed (sender, nonce) kills any different-hash pending
                # row on that slot — release it now instead of refusing
                # resubmits for the full TTL (Refs #717). Only a sealed tx
                # that itself held a slot can consume one: unsigned
                # protocol-internal txs carry a placeholder nonce and must
                # not trigger the sweep (#796).
                sender = tx.get("from") or tx.get("sender")
                nonce = tx.get("nonce")
                if isinstance(sender, str) and sender and isinstance(nonce, int) and _tx_slot_key(tx) is not None:
                    superseded = mempool.remove_superseded(self._chain_id, sender, nonce)
                    if superseded:
                        logger.info(
                            "Dropped %d superseded pending tx(s) for (%s, nonce %d)",
                            superseded,
                            sender,
                            nonce,
                        )
            if evicted:
                logger.info("Evicted %s included transaction(s) from mempool", evicted)
        # mempool backend is pluggable; eviction is best-effort
        except Exception as exc:  # noqa: BLE001
            logger.warning("Mempool eviction after block import failed: %s", exc)

    def _verified_death_entries(self, session: Session, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """#5300/#5307: the subset of stamped entries carrying a reproducible terminal-death
        proof. Verification ignores the free-text reason — unsigned noise — and asks
        the property directly: the sender's confirmed nonce in post-application chain
        state has passed the transaction's nonce. Nonce slots only move forward, so a
        passed slot can never be retried — terminal death, reproducible identically on
        every host.

        #5307: sender and nonce must be tied to the transaction itself, not the
        entry — both entry fields are attacker-controlled unsigned metadata, so the
        #5300 check could be passed with a made-up entry naming any account whose
        nonce had moved on. The transaction is resolved from the local mempool (the
        only place a not-yet-sealed tx exists); an entry about a tx the node does
        not hold proves nothing locally and strips, fail closed. Nonce-exempt
        protocol writes — unsigned, their placeholder nonce rewritten at apply —
        can never be death-proven by a nonce at all (the #5070 consumer's own
        doctrine) and always strip. Stored metadata thereby becomes per-node
        verified-vs-own-view; that divergence is honest — no node can write off a
        lock it could not itself prove dead, and the metadata is outside the block
        hash either way."""
        from .base_models import Account
        from .mempool import get_mempool
        from .mempool_common import _tx_slot_key, mempool_response_tx_hash

        # mempool backend pluggable; an unreadable pool proves nothing — fail closed
        try:
            pending = get_mempool().pending_tx_contents(self._chain_id)
        except Exception:  # noqa: BLE001
            logger.warning("rejected_txs verification: mempool unreadable — stripping all entries fail-closed")
            return []
        by_hash: dict[str, dict[str, Any]] = {}
        for content in pending:
            by_hash[mempool_response_tx_hash(content)] = content

        verified: list[dict[str, Any]] = []
        for entry in entries:
            tx_content = by_hash.get(str(entry.get("tx_hash") or ""))
            if tx_content is None:
                continue
            slot = _tx_slot_key(tx_content)
            if slot is None:
                # Unsigned nonce-exempt protocol write: its nonce is rewritten at
                # apply, so no nonce arithmetic can ever prove it dead.
                continue
            sender = str(tx_content.get("from") or tx_content.get("sender") or "")
            nonce = tx_content.get("nonce")
            if not sender or not isinstance(nonce, int) or isinstance(nonce, bool):
                continue
            account = session.exec(
                select(Account).where(Account.chain_id == self._chain_id, Account.address == sender)
            ).first()
            if account is not None and isinstance(account.nonce, int) and account.nonce > nonce:
                verified.append(entry)
        return verified

    def _sanitize_rejected_entries(self, session: Session, block_data: dict[str, Any], block_version: int) -> None:
        """#5300 (v53): rewrite the block metadata's ``rejected_txs`` in place so it
        carries only entries with a reproducible terminal-death proof — every
        downstream consumer (rejected-row replication, mempool eviction, the stored
        metadata the death-proof scan reads) then sees truthful data with no
        consumer-side changes. Pre-rung blocks pass through byte-identical."""
        if block_version < 53:
            return
        entries = self._block_rejected_txs(block_data)
        if not entries:
            return
        verified = self._verified_death_entries(session, entries)
        if len(verified) == len(entries):
            return
        stripped = len(entries) - len(verified)
        metrics_registry.increment("sync_rejected_entries_stripped_total", float(stripped))
        logger.warning(
            "Stripped %d unverifiable rejected_txs entries at height %s (kept %d) — unsigned metadata is a hint, not evidence",
            stripped,
            block_data.get("height"),
            len(verified),
        )
        raw = block_data.get("block_metadata")
        metadata: Any = None
        if isinstance(raw, str):
            try:
                metadata = json.loads(raw)
            except (RecursionError, TypeError, ValueError):
                return
        elif isinstance(raw, dict):
            metadata = dict(raw)
        else:
            return
        if not isinstance(metadata, dict):
            return
        metadata["rejected_txs"] = verified
        block_data["block_metadata"] = json.dumps(metadata)

    @staticmethod
    def _block_rejected_txs(block_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply-rejected tx identities the proposer stamped in block_metadata (#1248)."""
        raw = block_data.get("block_metadata")
        if not raw:
            return []
        try:
            metadata = json.loads(raw) if isinstance(raw, str) else raw
        except (RecursionError, TypeError, ValueError):
            return []
        entries = metadata.get("rejected_txs") if isinstance(metadata, dict) else None
        if not isinstance(entries, list):
            return []
        return [e for e in entries if isinstance(e, dict) and isinstance(e.get("tx_hash"), str) and e["tx_hash"]]

    def _persist_import_rejections(
        self, session: Session, block_data: dict[str, Any], *, close_pending_locks: bool = False
    ) -> None:
        """Write service-state ``rejected`` rows for txs the proposer reports as
        apply-rejected, so every host's chain.db carries the terminal marker
        the mempool admission and sweeper paths consult (R14-M1, #1248).

        Sparse rows: the full envelope never left the proposer's mempool, so
        only the slot-identifying fields travel in block_metadata. A row
        already ``confirmed`` is left untouched — sealing beats rejection.
        Best-effort per entry: a malformed metadata entry must not fail the
        block import.
        """
        entries = self._block_rejected_txs(block_data)
        if not entries:
            return
        height = int(block_data.get("height") or 0)
        proposer = str(block_data.get("proposer") or "")
        # One existence probe for the whole batch (#2762): the per-entry
        # SELECT this replaces ran N queries inside the import commit.
        # Duplicated tx_hash entries collapse to the first — a second pending
        # insert for the same (chain_id, tx_hash) would fail the commit.
        unique_entries: dict[str, dict[str, Any]] = {}
        for e in entries:
            unique_entries.setdefault(e["tx_hash"], e)
        existing_rows: dict[str, ChainTransaction] = {}
        try:
            rows = session.exec(
                select(ChainTransaction).where(
                    ChainTransaction.chain_id == self._chain_id,
                    ChainTransaction.tx_hash.in_(list(unique_entries)),  # type: ignore[attr-defined]
                )
            ).all()
            existing_rows = {row.tx_hash: row for row in rows}
        except SQLAlchemyError as exc:
            logger.warning("Rejected-tx existence probe failed for height %s: %s", height, exc)
            return
        for tx_hash, e in unique_entries.items():
            nonce = e.get("nonce")
            try:
                existing = existing_rows.get(tx_hash)
                metadata_note = f"apply-rejected by proposer {proposer} at height {height}: {e.get('reason', '')}"
                if existing is not None:
                    if existing.status != "confirmed":
                        existing.status = "rejected"
                        existing.tx_metadata = metadata_note
                        session.add(existing)
                        # #4999 (quorum recovery only): reproduce the
                        # proposer-side #2251 side effect — a rejected
                        # BRIDGE_LOCK closes its node-local pending transfer.
                        if close_pending_locks and (existing.type or "").upper() == "BRIDGE_LOCK":
                            bridge_lock_guard.fail_pending_lock_transfer(session, self._chain_id, tx_hash)
                    continue
                sparse_type = str(e.get("type") or "TRANSFER").upper()
                session.add(
                    ChainTransaction(
                        chain_id=self._chain_id,
                        tx_hash=tx_hash,
                        sender=str(e.get("sender") or ""),
                        recipient="",
                        payload={},
                        nonce=nonce if isinstance(nonce, int) and not isinstance(nonce, bool) else 0,
                        value=0,
                        fee=0,
                        type=sparse_type,
                        status="rejected",
                        block_height=None,
                        tx_metadata=metadata_note,
                    )
                )
                # #4999 (quorum recovery only): same close-out for a lock the
                # node never applied — the pending transfer must not squat.
                if close_pending_locks and sparse_type == "BRIDGE_LOCK":
                    bridge_lock_guard.fail_pending_lock_transfer(session, self._chain_id, tx_hash)
            except (SQLAlchemyError, ValueError, TypeError, KeyError, AttributeError) as exc:
                logger.warning("Failed to record import-side rejection for tx %s: %s", tx_hash, exc)

    def _evict_rejected_from_mempool(self, block_data: dict[str, Any]) -> None:
        """Drop apply-rejected txs this block's metadata names from the local
        mempool — they can never seal and otherwise squat their (sender,
        nonce) slot until TTL (R14-M1, #1248). Best-effort: a mempool failure
        must never turn into a block-import failure."""
        entries = self._block_rejected_txs(block_data)
        if not entries:
            return
        try:
            from .mempool import get_mempool

            mempool = get_mempool()
            evicted = 0
            for e in entries:
                if mempool.remove(e["tx_hash"], self._chain_id):
                    evicted += 1
                    # #1999: name the tx and the proposer's verdict reason —
                    # the count-only summary left probes unable to tell which
                    # rejection fired.
                    logger.info(
                        "Evicted apply-rejected tx %s from mempool at height %s (reason: %s)",
                        e["tx_hash"],
                        block_data.get("height"),
                        e.get("reason") or "unspecified",
                    )
            if evicted:
                logger.info(
                    "Evicted %d apply-rejected tx(s) from mempool at height %s",
                    evicted,
                    block_data.get("height"),
                )
        # mempool backend is pluggable; eviction is best-effort
        except Exception as exc:  # noqa: BLE001
            logger.warning("Rejected-tx mempool eviction failed: %s", exc)
