"""``DatabaseMempool`` abort-requeue outbox (mempool split).

Mixin methods for ``DatabaseMempool``: the #4659 durable fallback for txs
whose proposal-abort ``mempool.add()`` requeue raised — the #4607 residual
the Audit Director flagged. A failed requeue parks the tx in
``mempool_requeue_outbox`` instead of losing it, and
``retry_requeue_outbox`` re-admits parked rows through full ``add``
admission at the next proposal selection. Rows are archived to
``mempool_requeue_dead_letter`` after
``mempool_requeue_outbox_max_attempts`` failed retries or
``mempool_requeue_outbox_ttl_seconds`` so permanent admission refusals
(sealed, outbid, pool full) cannot squat forever; an operator inspects the
dead-letter store and may deliberately requeue a row back to the outbox —
it is then admitted only through the normal ``add`` path. Import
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

    def pending_tx_content(self, chain_id: str, tx_hash: str) -> dict[str, Any] | None:
        """Content of a still-pooled tx, for operator seed resolution (#4962).

        Store errors propagate — a DB fault must surface as a 500, not as a
        misleading "no content resolvable" 404.
        """
        with Session(self._engine) as session:
            row = session.execute(
                text("SELECT content FROM mempool WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                {"chain_id": chain_id, "tx_hash": tx_hash},
            ).first()
        if row is None:
            return None
        content = json.loads(row[0])
        return content if isinstance(content, dict) else None

    def sealed_tx_content(
        self, chain_id: str, tx_hash: str
    ) -> (
        dict[str, Any] | None
    ):  # fail-open-ok: best-effort enrichment — the route still refuses with 404 when nothing resolves, so a lookup fault can never seed a row
        """Envelope (preferred) or payload of a sealed tx — what requeue re-add needs (#4962)."""
        try:
            with Session(self._engine) as session:
                row = session.execute(
                    text('SELECT envelope, payload FROM "transaction" WHERE chain_id=:chain_id AND tx_hash=:tx_hash'),
                    {"chain_id": chain_id, "tx_hash": tx_hash},
                ).first()
        except Exception:  # noqa: BLE001
            return None
        if row is None:
            return None
        for raw in row:
            if raw is None:
                continue
            try:
                content = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(content, dict):
                return content
        return None

    def seed_requeue_outbox(
        self,
        chain_id: str,
        tx_hash: str,
        content: dict[str, Any],
        *,
        error: str = "operator_seed",
    ) -> dict[str, Any]:
        """Deliberately park an operator-supplied row in the requeue outbox (#4962).

        Sandbox/DLQ-drill induction only — the RPC route gates this behind
        ``mempool_requeue_seed_enabled``. Unlike the best-effort
        ``record_requeue_failure`` abort path this RAISES on store failure so
        the operator gets an honest answer; the row is admitted only through
        the normal ``retry_requeue_outbox`` → ``add`` path, exactly like a
        naturally parked row.
        """
        if not isinstance(content, dict):
            raise ValueError("seed content must be a tx object")
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        with self._lock:
            with Session(self._engine) as session:
                existing = session.execute(
                    text("SELECT attempts FROM mempool_requeue_outbox WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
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
                    attempts = int(existing[0])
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
                    attempts = 0
                session.commit()
        metrics_registry.increment(f"mempool_requeue_parked_total_{chain_id}")
        metrics_registry.increment(f"mempool_requeue_seeded_total_{chain_id}")
        self._refresh_outbox_pending_gauge(chain_id)
        logger.warning(
            "[MEMPOOL] operator seeded requeue outbox row %s on %s (attempts=%s)",
            tx_hash,
            chain_id,
            attempts,
        )
        return {"tx_hash": tx_hash, "chain_id": chain_id, "seeded": True, "attempts": attempts}

    def _drop_requeue_row(self, chain_id: str, tx_hash: str) -> None:
        with Session(self._engine) as session:
            session.execute(
                text("DELETE FROM mempool_requeue_outbox WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                {"chain_id": chain_id, "tx_hash": tx_hash},
            )
            session.commit()

    def _archive_requeue_row(self, chain_id: str, tx_hash: str, reason: str) -> None:
        """Move an exhausted outbox row to the dead-letter store (#4884)."""
        now = time.time()
        try:
            with Session(self._engine) as session:
                row = session.execute(
                    text(
                        "SELECT content, created_at, attempts, last_error FROM mempool_requeue_outbox "
                        "WHERE chain_id=:chain_id AND tx_hash=:tx_hash"
                    ),
                    {"chain_id": chain_id, "tx_hash": tx_hash},
                ).first()
                if not row:
                    return
                content, created_at, attempts, last_error = row
                session.execute(
                    text(
                        "INSERT INTO mempool_requeue_dead_letter "
                        "(chain_id, tx_hash, content, created_at, attempts, last_error, terminal_reason, archived_at) "
                        "VALUES (:chain_id, :tx_hash, :content, :created_at, :attempts, :last_error, :reason, :archived_at) "
                        "ON CONFLICT(chain_id, tx_hash) DO UPDATE SET "
                        "content=excluded.content, attempts=excluded.attempts, last_error=excluded.last_error, "
                        "terminal_reason=excluded.terminal_reason, archived_at=excluded.archived_at"
                    ),
                    {
                        "chain_id": chain_id,
                        "tx_hash": tx_hash,
                        "content": content,
                        "created_at": created_at,
                        "attempts": attempts,
                        "last_error": last_error,
                        "reason": reason[:200],
                        "archived_at": now,
                    },
                )
                session.execute(
                    text("DELETE FROM mempool_requeue_outbox WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                    {"chain_id": chain_id, "tx_hash": tx_hash},
                )
                session.commit()
            metrics_registry.increment(f"mempool_requeue_dead_letter_total_{chain_id}")
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[MEMPOOL] failed to archive requeue outbox row %s on %s: %s",
                tx_hash,
                chain_id,
                exc,
            )

    def list_requeue_dead_letters(self, chain_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        """Read-only inspect of the dead-letter store (#4884).

        Returns each archived row's payload and exhaustion history so an
        operator can decide whether a requeue is warranted. Never mutates.
        """
        limit = max(1, min(int(limit), 1000))
        with Session(self._engine) as session:
            rows = session.execute(
                text(
                    "SELECT tx_hash, content, created_at, attempts, last_error, terminal_reason, archived_at "
                    "FROM mempool_requeue_dead_letter WHERE chain_id=:chain_id "
                    "ORDER BY archived_at DESC LIMIT :limit"
                ),
                {"chain_id": chain_id, "limit": limit},
            ).all()
        return [
            {
                "tx_hash": tx_hash,
                "content": json.loads(content),
                "created_at": created_at,
                "attempts": attempts,
                "last_error": last_error,
                "terminal_reason": terminal_reason,
                "archived_at": archived_at,
            }
            for tx_hash, content, created_at, attempts, last_error, terminal_reason, archived_at in rows
        ]

    def requeue_dead_letter(self, chain_id: str, tx_hash: str, *, confirm: bool = False) -> dict[str, Any]:
        """Deliberately return a dead-lettered tx to the requeue outbox (#4884).

        Operator recovery path: requires ``confirm=True`` — the caller's
        explicit acknowledgement that this tx should get another admission
        cycle. The row moves back to ``mempool_requeue_outbox`` with a fresh
        attempts/TTL clock and is admitted ONLY by the normal
        ``retry_requeue_outbox`` → ``add`` path, so it passes through full
        admission validation; this method never calls ``add`` itself and can
        never auto-admit. Every requeue is logged and counted.
        """
        if not confirm:
            raise ValueError("requeue_dead_letter requires confirm=True — dead-letter recovery must be deliberate")
        with self._lock:
            with Session(self._engine) as session:
                row = session.execute(
                    text(
                        "SELECT content, terminal_reason FROM mempool_requeue_dead_letter "
                        "WHERE chain_id=:chain_id AND tx_hash=:tx_hash"
                    ),
                    {"chain_id": chain_id, "tx_hash": tx_hash},
                ).first()
                if row is None:
                    raise KeyError(f"no dead-letter row for {tx_hash} on {chain_id}")
                content, terminal_reason = row
                session.execute(
                    text("DELETE FROM mempool_requeue_dead_letter WHERE chain_id=:chain_id AND tx_hash=:tx_hash"),
                    {"chain_id": chain_id, "tx_hash": tx_hash},
                )
                session.execute(
                    text(
                        "INSERT INTO mempool_requeue_outbox "
                        "(chain_id, tx_hash, content, created_at, attempts, last_error) "
                        "VALUES (:chain_id, :tx_hash, :content, :created_at, 0, :error) "
                        "ON CONFLICT(chain_id, tx_hash) DO UPDATE SET "
                        "content=excluded.content, attempts=0, last_error=excluded.last_error, "
                        "created_at=excluded.created_at"
                    ),
                    {
                        "chain_id": chain_id,
                        "tx_hash": tx_hash,
                        "content": content,
                        "created_at": time.time(),
                        "error": f"operator_requeue (was {terminal_reason})"[:500],
                    },
                )
                session.commit()
        logger.warning(
            "[MEMPOOL] operator requeued dead-letter tx %s on %s (terminal_reason=%s)",
            tx_hash,
            chain_id,
            terminal_reason,
        )
        metrics_registry.increment(f"mempool_requeue_dead_letter_requeued_total_{chain_id}")
        return {"tx_hash": tx_hash, "chain_id": chain_id, "terminal_reason": terminal_reason, "requeued": True}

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
                    reason = "max_attempts" if attempts + 1 > max_attempts else "ttl_exceeded"
                    self._archive_requeue_row(chain_id, tx_hash, reason)
                    logger.warning(
                        "[MEMPOOL] archived requeue outbox row %s on %s to dead-letter (attempts=%s age=%.0fs reason=%s)",
                        tx_hash,
                        chain_id,
                        attempts,
                        age,
                        reason,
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
