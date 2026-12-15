"""``DatabaseMempool`` abort-requeue outbox (mempool split).

Mixin methods for ``DatabaseMempool``: the #4659 durable fallback for txs
whose proposal-abort ``mempool.add()`` requeue raised — the #4607 residual
the Audit Director flagged. A failed requeue parks the tx in
``mempool_requeue_outbox`` instead of losing it, and
``retry_requeue_outbox`` re-admits parked rows through full ``add``
admission at the next proposal selection. Rows are dropped after
``mempool_requeue_outbox_max_attempts`` failed retries or
``mempool_requeue_outbox_ttl_seconds`` so permanent admission refusals
(sealed, outbid, pool full) cannot squat forever. Import
``aitbc_chain.mempool`` first (it wires these mixins into the class); this
module is not meant to be imported directly."""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlmodel import Session

from .metrics import metrics_registry

logger = logging.getLogger("aitbc_chain.mempool")


class _DbRequeueMixin:
    """``DatabaseMempool`` requeue-outbox record/retry paths."""

    # Attributes supplied by ``DatabaseMempool`` at runtime; declared here so
    # mypy can check the mixin standalone (same convention as the poa split).
    _engine: Any
    _lock: Any

    if TYPE_CHECKING:

        def add(self, *args: Any, **kwargs: Any) -> Any: ...

    def record_requeue_failure(self, chain_id: str, tx_hash: str, content: dict[str, Any], error: str) -> None:
        """Park a tx whose abort-requeue ``add`` raised, durably.

        Best-effort by contract: this runs on an abort path that must not be
        diverted by the fallback, so every failure is logged and swallowed.
        """
        try:
            canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
            with self._lock:
                with Session(self._engine) as session:
                    existing = session.execute(
                        text("SELECT 1 FROM mempool_requeue_outbox WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                        {"chain_id": chain_id, "tx_hash": tx_hash},
                    ).first()
                    if existing:
                        session.execute(
                            text(
                                "UPDATE mempool_requeue_outbox "
                                "SET content=:content, last_error=:error "
                                "WHERE chain_id=:chain_id AND tx_hash=:tx_hash"
                            ),
                            {
                                "content": canonical,
                                "error": error[:500],
                                "chain_id": chain_id,
                                "tx_hash": tx_hash,
                            },
                        )
                    else:
                        session.execute(
                            text(
                                "INSERT INTO mempool_requeue_outbox "
                                "(chain_id, tx_hash, content, created_at, attempts, last_error) "
                                "VALUES (:chain_id, :tx_hash, :content, :created_at, 0, :error)"
                            ),
                            {
                                "chain_id": chain_id,
                                "tx_hash": tx_hash,
                                "content": canonical,
                                "created_at": time.time(),
                                "error": error[:500],
                            },
                        )
                    session.commit()
            metrics_registry.increment(f"mempool_requeue_parked_total_{chain_id}")
            self._refresh_outbox_pending_gauge(chain_id)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[MEMPOOL] failed to persist requeue outbox row for %s on %s: %s",
                tx_hash,
                chain_id,
                exc,
            )

    def _drop_requeue_row(self, chain_id: str, tx_hash: str) -> None:
        with Session(self._engine) as session:
            session.execute(
                text("DELETE FROM mempool_requeue_outbox WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                {"chain_id": chain_id, "tx_hash": tx_hash},
            )
            session.commit()

    def _bump_requeue_attempt(self, chain_id: str, tx_hash: str, error: Exception) -> None:
        try:
            with Session(self._engine) as session:
                session.execute(
                    text(
                        "UPDATE mempool_requeue_outbox "
                        "SET attempts=attempts+1, last_error=:error "
                        "WHERE chain_id=:chain_id AND tx_hash=:tx_hash"
                    ),
                    {"error": str(error)[:500], "chain_id": chain_id, "tx_hash": tx_hash},
                )
                session.commit()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[MEMPOOL] failed to bump requeue outbox attempts for %s on %s: %s",
                tx_hash,
                chain_id,
                exc,
            )

    def _refresh_outbox_pending_gauge(self, chain_id: str) -> None:
        """Publish the parked-row depth for backlog alerting (#4704).

        Sampled on park and on each proposal-selection retry pass; nodes that
        never touch the outbox emit no series, which correctly reads as "no
        backlog". Best-effort: a gauge failure must not divert the retry or
        park paths that call it.
        """
        try:
            with Session(self._engine) as session:
                pending = session.execute(
                    text("SELECT COUNT(*) FROM mempool_requeue_outbox WHERE chain_id=:chain_id"),
                    {"chain_id": chain_id},
                ).scalar_one()
            metrics_registry.set_gauge(f"mempool_requeue_outbox_pending_{chain_id}", float(pending))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[MEMPOOL] requeue outbox pending gauge refresh failed on %s: %s", chain_id, exc)

    def retry_requeue_outbox(self, chain_id: str | None = None) -> int:
        """Re-admit parked abort-requeue txs through full ``add`` admission.

        Called once per proposal selection (before drain/peek_reserve) so a
        tx parked by a transient store error gets another admission attempt
        on the very next round. Returns the number readmitted.
        """
        from .config import settings

        if chain_id is None:
            chain_id = settings.chain_id
        max_attempts = max(1, settings.mempool_requeue_outbox_max_attempts)
        ttl = max(0, settings.mempool_requeue_outbox_ttl_seconds)
        now = time.time()
        with self._lock:
            with Session(self._engine) as session:
                rows = session.execute(
                    text(
                        "SELECT tx_hash, content, attempts, created_at FROM mempool_requeue_outbox "
                        "WHERE chain_id=:chain_id ORDER BY created_at"
                    ),
                    {"chain_id": chain_id},
                ).all()
            readmitted = 0
            for tx_hash, content, attempts, created_at in rows:
                age = now - float(created_at)
                if attempts + 1 > max_attempts or (ttl and age > ttl):
                    self._drop_requeue_row(chain_id, tx_hash)
                    logger.warning(
                        "[MEMPOOL] dropping requeue outbox row %s on %s (attempts=%s age=%.0fs)",
                        tx_hash,
                        chain_id,
                        attempts,
                        age,
                    )
                    metrics_registry.increment(f"mempool_requeue_dropped_total_{chain_id}")
                    continue
                try:
                    tx = json.loads(content)
                    if not isinstance(tx, dict):
                        raise ValueError("outbox content is not a tx object")
                    self.add(tx, chain_id=chain_id, tx_hash=tx_hash)
                except Exception as exc:  # noqa: BLE001
                    self._bump_requeue_attempt(chain_id, tx_hash, exc)
                    continue
                self._drop_requeue_row(chain_id, tx_hash)
                readmitted += 1
            self._refresh_outbox_pending_gauge(chain_id)
        if readmitted:
            logger.info("[MEMPOOL] readmitted %s txs from requeue outbox on %s", readmitted, chain_id)
            metrics_registry.increment(f"mempool_requeue_readmitted_total_{chain_id}", float(readmitted))
        return readmitted
