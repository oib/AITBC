"""Cross-chain bridge block header, Merkle proof, and finality verification."""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import col, select

from aitbc.bridge import BridgeBlockHeader as SDKHeader, validate_block_header
from aitbc.utils import ait_to_units

from ..config import settings
from ..logger import get_logger
from ..models import BridgeBlockHeader
from ..state.merkle_patricia_trie import MerklePatriciaTrie
from .bridge_base import BridgeBase

logger = get_logger(__name__)

_T = TypeVar("_T")


class BridgeFinalityMixin(BridgeBase):
    """Remote block header storage and cryptographic finality checks."""

    # Protocol base declares the attributes the concrete CrossChainBridge sets.

    # v0.7.2 §B3-B6: Merkle proof, block header, finality, epoch tracking
    # ------------------------------------------------------------------

    # #1290: backoff schedule for sqlite "database is locked" retries. The
    # per-connection busy_timeout (60 s) already absorbs short holds; these
    # retries cover a foreign long write transaction. Capped by
    # ``bridge_header_lock_retry_seconds`` and the caller's pass deadline.
    _HEADER_LOCK_RETRY_BASE_SECONDS = 1.0
    _HEADER_LOCK_RETRY_MAX_SECONDS = 30.0

    # #4938: fields covered by the canonical header signature message
    # (``aitbc.bridge.verification.build_verification_message``). chain_id
    # and height identify the row and cannot change on update.
    _SIGNED_HEADER_FIELDS = ("hash", "parent_hash", "proposer", "state_root", "bridge_state_root", "signature")

    @staticmethod
    def _is_sqlite_lock_error(exc: BaseException) -> bool:
        """True for sqlite 'database is locked' through SQLAlchemy wrapping."""
        orig = getattr(exc, "orig", None) or exc
        text = f"{orig} {exc}".lower()
        return "database is locked" in text or "database table is locked" in text

    @contextmanager
    def _bridge_header_writer_lock(self, chain_id: str) -> Iterator[bool]:
        """Single-writer advisory lock for bridge header mirroring (#1290).

        Every process running the app lifespan — each ``--workers`` uvicorn
        process of the RPC unit and of the island RPC unit — runs the bridge
        finalizer and mirrors the same chain's headers into the same
        ``chain.db``. N processes meant N identical writers queueing on the
        WAL write lock; on node1 the losers burned their whole busy_timeout
        and dropped batches. A non-blocking ``flock`` next to the DB lets
        exactly one process mirror at a time; losers skip the pass and retry
        on the next monitor interval. The winner may vary per pass — the
        mirrored rows are a pure function of the local ``block`` table, so
        any holder produces identical output. If the lock path cannot be
        resolved the pass proceeds unlocked (pre-#1290 behaviour).
        """
        try:
            db_path = settings.get_db_path(chain_id)
            lock_path = Path(f"{db_path}.bridge-writer.lock")
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        # fail-open by design: mirror is a derived cache
        except Exception as e:  # noqa: BLE001
            logger.debug("bridge writer lock unavailable, running unlocked: %s", type(e).__name__)
            # Unresolvable path or unwritable dir: the mirror is a derived
            # cache — run unlocked rather than skip syncing entirely.
            yield True
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def _run_with_header_lock_retry(self, fn: Callable[[], _T], chain_id: str, deadline: float | None = None) -> _T:
        """Run ``fn`` retrying sqlite lock errors with capped backoff (#1290).

        ``busy_timeout`` covers holds up to 60 s per attempt; node1 observed
        36–126 s holds, so a single attempt still dropped the batch. Retries
        stop at ``bridge_header_lock_retry_seconds`` total or the caller's
        pass ``deadline``, whichever binds first; any non-lock error — and a
        lock error out of budget — propagates unchanged.
        """
        # int seconds, not a float — the no-float-money ratchet bans float()
        # here; arithmetic against time.monotonic() promotes as needed.
        budget = max(0, int(getattr(settings, "bridge_header_lock_retry_seconds", 120) or 0))
        started = time.monotonic()
        delay = self._HEADER_LOCK_RETRY_BASE_SECONDS
        attempt = 0
        while True:
            try:
                return fn()
            # inspect-and-reraise: any lock-shaped error must retry regardless of which driver wrapped it
            except Exception as exc:  # noqa: BLE001
                if not self._is_sqlite_lock_error(exc):
                    raise
                attempt += 1
                now = time.monotonic()
                remaining = budget - (now - started)
                if deadline is not None:
                    remaining = min(remaining, deadline - now)
                if remaining <= 0:
                    raise
                logger.warning(
                    "Bridge header store for %s hit sqlite lock (attempt %d); retrying in %.1fs (%.0fs budget left)",
                    chain_id,
                    attempt,
                    min(delay, remaining),
                    remaining,
                )
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, self._HEADER_LOCK_RETRY_MAX_SECONDS)

    def _get_block_header(self, chain_id: str, height: int) -> BridgeBlockHeader | None:
        """Look up a stored remote block header by chain_id + height (B2/B3)."""
        with self._session_for(chain_id) as session:
            return session.exec(
                select(BridgeBlockHeader).where(
                    BridgeBlockHeader.chain_id == chain_id,
                    BridgeBlockHeader.height == height,
                )
            ).first()

    def store_block_header(self, header_data: dict[str, Any]) -> BridgeBlockHeader:
        """Store or update a remote chain block header (B2/B4).

        Called by the RPC endpoint ``POST /bridge/block-headers`` or
        internally when a new block is learned from gossip/RPC.
        Updates confirmation counts for existing headers on the same chain.

        v0.10.16: When bridge_release_enabled is True, confirmation_count and
        finality_confirmed are derived from the verified chain (block height
        and subsequent confirmations) instead of trusting caller-supplied values.

        #1290: the store runs under ``_run_with_header_lock_retry`` so a
        foreign long write transaction delays the commit instead of failing
        the request on the first busy_timeout expiry.
        """
        chain_id = str(header_data["chain_id"])
        return self._run_with_header_lock_retry(lambda: self._store_block_header_once(header_data), chain_id)

    def _guard_header_signature_update(self, existing: BridgeBlockHeader, header_data: dict[str, Any]) -> None:
        """Reject an update that would strand a verified header (#4938).

        ``aitbc bridge store-header`` signs the proof payload, not the
        canonical header message, so the signature it posts recovers a
        foreign address. Stored verbatim it fails
        ``_verify_block_header_signature`` and every proof anchored at this
        (chain, height) is rejected — pending locks on the block can never
        release (PLAYER-G3-STORE-HEADER-OVERWRITES-SIG-1).

        When an update would change the signed field set, the *result* is
        verified before anything is written: an update that would leave a
        currently-verifiable header unverifiable raises ``ValueError`` (the
        RPC maps it to 400) while the row is still intact, so the verified
        signature — and the locks it anchors — survive. Rows that do not
        currently verify are left alone: there is nothing left to protect,
        and refusing their repair would only deepen the strand.
        """
        merged = {
            field: header_data[field] if field in header_data else getattr(existing, field)
            for field in self._SIGNED_HEADER_FIELDS
        }
        if all(getattr(existing, field) == merged[field] for field in self._SIGNED_HEADER_FIELDS):
            return
        if not self._verify_block_header_signature(existing):
            return
        candidate = BridgeBlockHeader(
            chain_id=existing.chain_id,
            height=existing.height,
            hash=merged["hash"],
            parent_hash=merged["parent_hash"],
            proposer=merged["proposer"],
            state_root=merged["state_root"],
            bridge_state_root=merged["bridge_state_root"],
            signature=merged["signature"],
        )
        if not self._verify_block_header_signature(candidate):
            raise ValueError(
                f"block header update for {existing.chain_id} height {existing.height} rejected: "
                "the update would replace a verified header signature with one that does not verify"
            )

    def _store_block_header_once(self, header_data: dict[str, Any]) -> BridgeBlockHeader:
        chain_id = header_data["chain_id"]
        height = header_data["height"]
        release_enabled = getattr(settings, "bridge_release_enabled", False)
        with self._session_for(chain_id) as session:
            existing = session.exec(
                select(BridgeBlockHeader).where(
                    BridgeBlockHeader.chain_id == chain_id,
                    BridgeBlockHeader.height == height,
                )
            ).first()
            if existing:
                self._guard_header_signature_update(existing, header_data)
                # Update fields
                existing.hash = header_data.get("hash", existing.hash)
                existing.parent_hash = header_data.get("parent_hash", existing.parent_hash)
                existing.proposer = header_data.get("proposer", existing.proposer)
                existing.state_root = header_data.get("state_root", existing.state_root)
                existing.bridge_state_root = header_data.get("bridge_state_root", existing.bridge_state_root)
                existing.signature = header_data.get("signature", existing.signature)
                # In production release paths, do not trust caller-supplied
                # confirmation/finality; derive them from stored chain data.
                if not release_enabled:
                    if "confirmation_count" in header_data:
                        existing.confirmation_count = int(header_data["confirmation_count"])
                    if "finality_confirmed" in header_data:
                        existing.finality_confirmed = bool(header_data["finality_confirmed"])
                session.add(existing)
                session.commit()
                session.refresh(existing)
                # Update finality status
                self._update_finality(chain_id, existing, session)
                return existing
            else:
                # New header starts with 0 confirmations in production; dev/test
                # networks with the release fence disabled may use caller values.
                confirmation_count = 0 if release_enabled else int(header_data.get("confirmation_count", 0))
                finality_confirmed = False if release_enabled else bool(header_data.get("finality_confirmed", False))
                header = BridgeBlockHeader(
                    chain_id=chain_id,
                    height=height,
                    hash=header_data["hash"],
                    parent_hash=header_data.get("parent_hash", "0x" + "00" * 32),
                    proposer=header_data["proposer"],
                    state_root=header_data.get("state_root", ""),
                    bridge_state_root=header_data.get("bridge_state_root", ""),
                    signature=header_data.get("signature", ""),
                    confirmation_count=confirmation_count,
                    finality_confirmed=finality_confirmed,
                )
                session.add(header)
                session.commit()
                session.refresh(header)
                # Update confirmation counts for all headers on this chain
                self._increment_confirmations(chain_id, height, session)
                self._update_finality(chain_id, header, session)
                return header

    @staticmethod
    def _insert_header_once(session: Any, row: BridgeBlockHeader) -> bool:
        """INSERT ``row`` unless its (chain_id, height) is already stored (#828).

        The existence check in ``_store_header_batch`` and the INSERT are two
        statements, so a second process mirroring the same newest header (another
        ``--workers`` process, or the island unit, whose ``SUPPORTED_CHAINS`` lists
        the same chain) can store it in between; the commit then died on
        ``uix_bridge_block_chain_height`` and rolled back the whole batch. The
        conflict is now answered in the statement itself: True when this call
        inserted the row, False when someone else already had, so the caller
        counts and confirms only what it stored.
        """
        dialect = session.get_bind().dialect.name
        insert: Any
        if dialect == "sqlite":
            insert = sqlite_insert
        elif dialect == "postgresql":
            insert = postgresql_insert
        else:
            session.add(row)
            return True
        result = session.execute(
            insert(BridgeBlockHeader)
            .values(**row.model_dump(exclude={"id"}))
            .on_conflict_do_nothing(index_elements=["chain_id", "height"])
        )
        return bool(result.rowcount == 1)

    def _store_header_batch(self, chain_id: str, headers: list[dict[str, Any]]) -> int:
        """Store a batch of local-chain headers with ONE commit (BRIDGE-FINALIZER-LOCK-1).

        ``store_block_header`` commits per header, and on a slow disk each
        commit fsync holds the sqlite write lock for ~1 s -- a restart backfill
        of hundreds of headers then starves block appends (the node0 stall,
        #768). This stores up to ``bridge_header_commit_batch`` headers per
        commit while keeping identical semantics: per-header confirmation
        increments and finality flagging still run once per new header, just
        inside the batch transaction instead of committing each time.
        """
        if not headers:
            return 0
        stored = 0
        with self._session_for(chain_id) as session:
            for header_data in headers:
                height = int(header_data["height"])
                existing = session.exec(
                    select(BridgeBlockHeader).where(
                        BridgeBlockHeader.chain_id == chain_id,
                        BridgeBlockHeader.height == height,
                    )
                ).first()
                if existing:
                    continue
                row = BridgeBlockHeader(
                    chain_id=chain_id,
                    height=height,
                    hash=header_data["hash"],
                    parent_hash=header_data.get("parent_hash", "0x" + "00" * 32),
                    proposer=header_data["proposer"],
                    state_root=header_data.get("state_root", ""),
                    bridge_state_root=header_data.get("bridge_state_root", ""),
                    signature=header_data.get("signature", ""),
                    confirmation_count=0,
                    finality_confirmed=False,
                )
                if not self._insert_header_once(session, row):
                    continue
                stored += 1
                self._increment_confirmations(chain_id, height, session, commit=False)
            session.flush()
            for row in session.exec(
                select(BridgeBlockHeader).where(
                    BridgeBlockHeader.chain_id == chain_id,
                    BridgeBlockHeader.height.in_([int(h["height"]) for h in headers]),  # type: ignore[attr-defined]
                )
            ).all():
                self._update_finality(chain_id, row, session, commit=False)
            session.commit()
        return stored

    def _increment_confirmations(self, chain_id: str, new_height: int, session: Any, commit: bool = True) -> None:
        """Increment confirmation counts for earlier blocks on a chain, up to a cap (B5).

        When a new block at height H is stored, every existing block at
        height < H whose count is still below the cap gets its
        confirmation_count incremented by 1. Finality is derived from the
        updated confirmation count rather than caller input.

        Both steps are single UPDATE statements. What they replace was a
        read-modify-write over ORM instances that loaded *every* earlier header
        on the chain, once per header stored -- so mirroring a backlog of N
        headers into a table already holding M cost O(M*N) row writes, which is
        why a backfill ran at 0.75 headers/second. The predicates are the ones
        the loop applied per row and the finality bump still reads the
        post-increment count, so the values written are unchanged;
        ``uix_bridge_block_chain_height`` covers (chain_id, height).

        ``synchronize_session=False`` is safe because this is reached only on
        the new-header branch of ``store_block_header``, which opens its own
        session and has loaded nothing into it but the row at ``new_height`` --
        and ``height < new_height`` excludes exactly that row, so no identity-map
        instance can go stale behind the bulk UPDATE.

        Counting stops at ``bridge_confirmation_count_cap``. Bumping every earlier
        header on every block rewrote the whole table each time -- 22,267 rows,
        12.5 MiB, ~3,200 WAL frames per block on every node (2026-10-01), 99.8% of
        the frames a block writes, and growing with chain height. A count above the deepest
        requirement is never read: ``_check_finality_for_transfer`` needs at most
        ``bridge_finality_blocks`` (large) or ``bridge_min_confirmations`` (small),
        and the finality flag keys off ``bridge_finality_blocks``. The cap is never
        below either, and defaults to 100 so an SDK caller with its own, deeper
        ``FinalityConfig`` still sees an accurate depth for any realistic setting.
        Rows already past the cap keep the count they have.
        """
        finality_blocks = getattr(settings, "bridge_finality_blocks", 6)
        cap = max(
            int(getattr(settings, "bridge_confirmation_count_cap", 100)),
            finality_blocks,
            int(getattr(settings, "bridge_min_confirmations", 3)),
        )
        bumped = session.execute(
            update(BridgeBlockHeader)
            .where(
                col(BridgeBlockHeader.chain_id) == chain_id,
                col(BridgeBlockHeader.height) < new_height,
                col(BridgeBlockHeader.confirmation_count) < cap,
            )
            .values(confirmation_count=col(BridgeBlockHeader.confirmation_count) + 1),
            execution_options={"synchronize_session": False},
        )
        # Runs whether or not anything was bumped: a row can already be past the cap and still
        # unflagged (caller-supplied counts while the release fence is down).
        flagged = session.execute(
            update(BridgeBlockHeader)
            .where(
                col(BridgeBlockHeader.chain_id) == chain_id,
                col(BridgeBlockHeader.height) < new_height,
                col(BridgeBlockHeader.confirmation_count) >= finality_blocks,
                col(BridgeBlockHeader.finality_confirmed).is_(False),
            )
            .values(finality_confirmed=True),
            execution_options={"synchronize_session": False},
        )
        if commit and (bumped.rowcount or flagged.rowcount):
            session.commit()

    def _update_finality(self, chain_id: str, header: BridgeBlockHeader, session: Any, commit: bool = True) -> None:
        """Update finality_confirmed flag based on confirmation count (B5)."""
        finality_blocks = getattr(settings, "bridge_finality_blocks", 6)
        if header.confirmation_count >= finality_blocks and not header.finality_confirmed:
            header.finality_confirmed = True
            session.add(header)
            if commit:
                session.commit()

    def _verify_block_header_signature(self, header: BridgeBlockHeader) -> bool:
        """Verify a block header's proposer signature (B4).

        Uses ``aitbc.bridge.verification.validate_block_header`` with the
        v0.7.1 validator set for membership checking. If no validator set
        is registered for the chain, only signature validity is checked
        (not membership). If the header has no signature, it's accepted
        only when ``bridge_block_signature_required`` is False.
        """
        sig_required = getattr(settings, "bridge_block_signature_required", True)
        if not header.signature:
            if sig_required:
                logger.warning("Block header has no signature and signatures are required")
                return False
            return True  # legacy mode — no signature required

        sdk_header = SDKHeader(
            chain_id=header.chain_id,
            height=header.height,
            hash=header.hash,
            parent_hash=header.parent_hash,
            proposer=header.proposer,
            state_root=header.state_root,
            bridge_state_root=header.bridge_state_root,
            signature=header.signature,
        )

        # F2: validator-set membership is required on every path. Without a
        # set, a header signed by any key — including the proof submitter's
        # own — would verify, so a missing or unreadable set fails closed.
        try:
            vset = self.get_validator_set(header.chain_id)
        except (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as e:
            logger.warning("Validator set lookup failed for chain=%s (%s); rejecting header", header.chain_id, e)
            return False

        if vset is None:
            logger.warning("No validator set registered for chain=%s; rejecting header", header.chain_id)
            return False

        # #1521: the header signature is the sealed block's consensus
        # proposal signature — height-gated domain preimages, hard cutover
        # at the armed activation height (mirrors sync_validator).
        from aitbc_chain.config import bridge_header_signature_domains

        signature_domains = bridge_header_signature_domains(header.height, "proposal")
        valid, error, _recovered = validate_block_header(sdk_header, vset, signature_domains=signature_domains)
        if not valid:
            logger.warning("Block header signature invalid: %s", error)
            return False
        return True

    def _verify_merkle_proof(self, state_root: str, proof: dict[str, Any]) -> bool:
        """Verify a Merkle proof against a state root (B3).

        Uses the Merkle Patricia Trie's ``verify_proof`` method via a
        wrapper that sets the expected root hash. The proof must include:
        - ``merkle_proof``: list of hex-encoded trie nodes
        - ``lock_tx_hash``: the key whose inclusion is being proven
        - ``lock_event``: the expected value at that key
        """
        merkle_proof = proof.get("merkle_proof", [])
        lock_key = proof.get("lock_tx_hash", "")
        lock_value = proof.get("lock_event", "")

        if not merkle_proof or not lock_key:
            logger.warning("Merkle proof missing required fields (merkle_proof, lock_tx_hash)")
            return False

        try:
            # Convert proof elements to bytes
            proof_bytes = []
            for p in merkle_proof:
                if isinstance(p, bytes):
                    proof_bytes.append(p)
                elif isinstance(p, str):
                    proof_bytes.append(bytes.fromhex(p.removeprefix("0x")))
                else:
                    logger.warning("Invalid merkle proof element type: %s", type(p))
                    return False

            # Use the Merkle Patricia Trie to verify
            trie = MerklePatriciaTrie()
            # The verify_proof method uses self.get_root() as the expected hash.
            # We need to verify against the remote state_root, so we patch
            # get_root to return the expected state root.
            state_root_bytes = bytes.fromhex(state_root.removeprefix("0x"))

            # Monkey-patch get_root to return the expected state root
            trie.get_root = lambda: state_root_bytes  # type: ignore[method-assign]

            key_bytes = lock_key.encode() if isinstance(lock_key, str) else lock_key
            value_bytes = lock_value.encode() if isinstance(lock_value, str) else lock_value

            return trie.verify_proof(key_bytes, value_bytes, proof_bytes)
        except (AttributeError, TypeError, ValueError) as e:
            logger.warning("Merkle proof verification error: %s", e)
            return False

    def _check_finality_for_transfer(self, header: BridgeBlockHeader, amount: int) -> bool:
        """Check if a block header has sufficient finality for a transfer (B5).

        Large transfers require full finality (bridge_finality_blocks
        confirmations). Small transfers require only
        bridge_min_confirmations. ``bridge_large_transfer_threshold`` is
        denominated in whole AIT; ``record.amount`` is in compute-units
        (1 AIT = 36,000,000), so the threshold is converted at the
        comparison — before the conversion the bare value was read as
        units, and every real transfer counted as large (#840).
        """
        min_confirmations = getattr(settings, "bridge_min_confirmations", 3)
        finality_blocks = getattr(settings, "bridge_finality_blocks", 6)
        large_threshold = ait_to_units(getattr(settings, "bridge_large_transfer_threshold", 10000))

        required = finality_blocks if amount >= large_threshold else min_confirmations
        # Fail closed on a nonsensical requirement (#3100): settings bounds
        # refuse <=0 at load, but a post-construction patch can still inject
        # one — and ``confirmation_count >= 0`` is trivially true.
        if not isinstance(required, int) or required < 1:
            logger.warning("Refusing bridge finality check with required=%r", required)
            return False
        if header.confirmation_count < required:
            logger.warning(
                "Insufficient finality: %d/%d confirmations (amount=%s, threshold=%s)",
                header.confirmation_count,
                required,
                amount,
                large_threshold,
            )
            return False
        return True

    def get_block_header_status(self, chain_id: str, height: int) -> dict[str, Any] | None:
        """Get a block header with finality status (B5 RPC helper)."""
        header = self._get_block_header(chain_id, height)
        if header is None:
            return None
        return {
            "chain_id": header.chain_id,
            "height": header.height,
            "hash": header.hash,
            "parent_hash": header.parent_hash,
            "proposer": header.proposer,
            "state_root": header.state_root,
            "signature": header.signature,
            "timestamp": header.timestamp.isoformat() if header.timestamp else None,
            "finality_confirmed": header.finality_confirmed,
            "confirmation_count": header.confirmation_count,
        }

    def get_oracle_status(self) -> dict[str, Any]:
        """Get bridge oracle/verification status (B7 RPC helper)."""
        # Aggregate in SQL — hydrating every BridgeBlockHeader row made the
        # endpoint scale with table size and widened the read window on
        # SQLite (#2994).
        with self._session_for() as session:
            rows = session.exec(
                select(
                    BridgeBlockHeader.chain_id,
                    func.count(),
                    func.count().filter(col(BridgeBlockHeader.finality_confirmed).is_(True)),
                ).group_by(BridgeBlockHeader.chain_id)
            ).all()
            chain_counts = {chain_id: int(total) for chain_id, total, _fin in rows}
            block_headers_total = sum(chain_counts.values())
            finalized = sum(int(fin or 0) for _cid, _total, fin in rows)

        return {
            "verification_mode": getattr(settings, "bridge_verification_mode", "in_process"),
            "min_confirmations": getattr(settings, "bridge_min_confirmations", 3),
            "finality_blocks": getattr(settings, "bridge_finality_blocks", 6),
            "large_transfer_threshold": getattr(settings, "bridge_large_transfer_threshold", 10000),
            "block_headers_total": block_headers_total,
            "block_headers_finalized": finalized,
            "block_headers_per_chain": chain_counts,
            "release_enabled": getattr(settings, "bridge_release_enabled", False),
            "multisig_enabled": getattr(settings, "bridge_multisig_enabled", False),
        }
