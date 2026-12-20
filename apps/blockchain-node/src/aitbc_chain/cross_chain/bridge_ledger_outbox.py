"""Durable outbox for failed shared bridge-ledger HTTP writes (#4881).

When ``register_transfer``, ``register_swap``, or ``write_status`` cannot
reach ``BRIDGE_LEDGER_URL``, the operation is parked in ``bridge_ledger_outbox``
on the local chain store and retried from the bridge finalizer loop with
bounded attempts and TTL — same recovery class as ``mempool_requeue_outbox``.

Nothing is ever silently lost: rows that exhaust attempts/TTL, or that the
ledger permanently rejects (4xx other than 404/408/429 — e.g. a monotonic
status write the ledger already superseded), move to
``bridge_ledger_outbox_dead`` with payload, attempt history and a terminal
reason. An operator inspects the dead-letter store and may deliberately
requeue a row — it returns to the outbox and is delivered only by the
normal replay path — or write it off as a resolved non-event. Dead rows
carry ``resolved_at``/``resolution``/``resolution_reason`` once settled;
only unresolved rows count toward ``bridge_ledger_outbox_dead_pending``.

``reconcile_bridge_ledger`` is status/proof-aware: it scans every known
chain's local store (fail-closed — a missing chain.db is skipped, never
materialized), reads each row back from the shared ledger, and acts only
on definitive evidence — a 404 re-parks the register, a ledger status
behind the local row re-parks the monotonic status writeback (which also
back-fills missing proof anchors), and a ledger ahead of the local row is
reported ``ledger_ahead`` as a no-op. Unreachable rows are counted, never
acted on. The pass is bounded by ``limit`` and a wall-clock timeout.

Store discipline (#408): every engine open is fail-closed
(``create_ok=False``) — runtime code repairs schema on an existing
chain.db but never materializes one. A missing store is reported through
``bridge_ledger_outbox_store_unavailable_total`` and a warning, not
silently created or silently dropped.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import text
from sqlmodel import Session, select

from ..config import settings
from ..database import ChainDbMissingError, ForeignChainDbError, get_engine
from ..metrics import metrics_registry

logger = logging.getLogger("aitbc_chain.bridge_ledger_outbox")

_LOCK = threading.Lock()
_SCHEMA_READY = False

_OP_REGISTER_TRANSFER = "register_transfer"
_OP_REGISTER_SWAP = "register_swap"
_OP_WRITE_STATUS = "write_status"

# Failure classes the replay assigns; mirrors bridge_ledger._request_status.
_KIND_OK = "ok"
_KIND_TRANSIENT = "transient"
_KIND_PERMANENT = "permanent"

# Monotonic lifecycle ranks — MUST mirror
# ``rpc.routers.bridge_ledger._STATUS_RANK`` (the ledger's authority). Kept
# local so this module never imports the router; a pin asserts equality.
_STATUS_RANK = {
    "pending": 0,
    "locked": 0,
    "confirmed": 1,
    "completed": 2,
    "failed": 2,
    "refunded": 2,
}

# Reconciliation bounds: the operator route clamps ``limit`` to this and the
# pass always carries a wall-clock timeout so a slow ledger cannot pin a
# worker for tens of minutes (#4881 respin — validator operational-bounds).
_RECONCILE_DEFAULT_LIMIT = 200
_RECONCILE_MAX_LIMIT = 500
_RECONCILE_DEFAULT_TIMEOUT_SECONDS = 60.0
_RECONCILE_MIN_TIMEOUT_SECONDS = 5.0
_RECONCILE_MAX_TIMEOUT_SECONDS = 300.0


def _note_store_unavailable(op: str) -> None:
    """Fail-closed store open was refused — count it and say so loudly.

    #408: runtime code never materializes ``chain.db``; when the local store
    is missing the operation simply is not parked — reconciliation can
    re-park it once the store is back, and the metric makes the gap visible.
    """
    metrics_registry.increment("bridge_ledger_outbox_store_unavailable_total")
    logger.warning(
        "bridge ledger outbox %s: local chain store unavailable (missing or undeclared chain.db) — "
        "operation not parked; reconciliation can re-park it once the store is back",
        op,
    )


def ensure_schema() -> None:
    global _SCHEMA_READY
    with _LOCK:
        if _SCHEMA_READY:
            return
        # Fail-closed (#408): create_ok=False — schema repair on an existing
        # store is fine, materializing a missing chain.db is not. A missing
        # store raises ChainDbMissingError to the caller, which reports it.
        engine = get_engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS bridge_ledger_outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        op TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT,
                        next_retry_at REAL NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_bridge_ledger_outbox_retry "
                    "ON bridge_ledger_outbox(next_retry_at, created_at)"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_bridge_ledger_outbox_entity_op "
                    "ON bridge_ledger_outbox(op, entity_id)"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS bridge_ledger_outbox_dead (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        op TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT,
                        terminal_reason TEXT NOT NULL,
                        archived_at REAL NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_bridge_ledger_outbox_dead_archived "
                    "ON bridge_ledger_outbox_dead(archived_at DESC)"
                )
            )
            # Resolution columns for the deliberate write-off path (#4881
            # respin): stores created before this change lack them — add
            # idempotently. Schema repair on an existing store is allowed;
            # only store *creation* is genesis/init-only.
            dead_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(bridge_ledger_outbox_dead)"))}
            for col, ddl in (
                ("resolved_at", "ALTER TABLE bridge_ledger_outbox_dead ADD COLUMN resolved_at REAL"),
                ("resolution", "ALTER TABLE bridge_ledger_outbox_dead ADD COLUMN resolution TEXT"),
                ("resolution_reason", "ALTER TABLE bridge_ledger_outbox_dead ADD COLUMN resolution_reason TEXT"),
            ):
                if col not in dead_cols:
                    conn.execute(text(ddl))
        _SCHEMA_READY = True


def _backoff_seconds(attempts: int) -> float:
    base_raw = getattr(settings, "bridge_ledger_outbox_retry_base_seconds", 2)
    cap_raw = getattr(settings, "bridge_ledger_outbox_retry_max_seconds", 300)
    base = max(1.0, float(base_raw) if isinstance(base_raw, (int, float)) else 2.0)
    cap = max(base, float(cap_raw) if isinstance(cap_raw, (int, float)) else 300.0)
    return float(min(cap, base * (2 ** min(attempts, 8))))


def _armed() -> bool:
    return bool((getattr(settings, "bridge_ledger_url", "") or "").strip())


def enqueue(op: str, entity_id: str, payload: dict[str, Any], error: str = "") -> None:
    """Park one ledger operation for later replay (idempotent on op+entity_id)."""
    if not _armed():
        return
    try:
        ensure_schema()
    except (ChainDbMissingError, ForeignChainDbError):
        _note_store_unavailable(f"enqueue {op} {entity_id}")
        return
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    now = time.time()
    try:
        with _LOCK:
            with Session(get_engine()) as session:
                existing = session.execute(
                    text("SELECT id FROM bridge_ledger_outbox WHERE op=:op AND entity_id=:eid"),
                    {"op": op, "eid": entity_id},
                ).first()
                if existing:
                    session.execute(
                        text(
                            "UPDATE bridge_ledger_outbox "
                            "SET payload=:payload, last_error=:err, next_retry_at=:nra "
                            "WHERE op=:op AND entity_id=:eid"
                        ),
                        {
                            "payload": canonical,
                            "err": error[:500],
                            "nra": now,
                            "op": op,
                            "eid": entity_id,
                        },
                    )
                else:
                    session.execute(
                        text(
                            "INSERT INTO bridge_ledger_outbox "
                            "(op, entity_id, payload, created_at, attempts, last_error, next_retry_at) "
                            "VALUES (:op, :eid, :payload, :created_at, 0, :err, :nra)"
                        ),
                        {
                            "op": op,
                            "eid": entity_id,
                            "payload": canonical,
                            "created_at": now,
                            "err": error[:500],
                            "nra": now,
                        },
                    )
                session.commit()
        metrics_registry.increment("bridge_ledger_outbox_enqueued_total")
        _refresh_gauges()
    except (ChainDbMissingError, ForeignChainDbError):
        _note_store_unavailable(f"enqueue {op} {entity_id}")
    except Exception as exc:  # noqa: BLE001
        logger.error("bridge ledger outbox enqueue failed op=%s id=%s: %s", op, entity_id, exc)


def _refresh_gauges() -> None:
    try:
        with Session(get_engine()) as session:
            pending = session.execute(text("SELECT COUNT(*) FROM bridge_ledger_outbox")).scalar_one()
            oldest = session.execute(text("SELECT MIN(created_at) FROM bridge_ledger_outbox")).scalar_one()
            dead = session.execute(
                text("SELECT COUNT(*) FROM bridge_ledger_outbox_dead WHERE resolved_at IS NULL")
            ).scalar_one()
        metrics_registry.set_gauge("bridge_ledger_outbox_pending", float(pending or 0))
        metrics_registry.set_gauge("bridge_ledger_outbox_dead_pending", float(dead or 0))
        if oldest:
            metrics_registry.set_gauge("bridge_ledger_outbox_oldest_age_seconds", max(0.0, time.time() - float(oldest)))
        else:
            metrics_registry.set_gauge("bridge_ledger_outbox_oldest_age_seconds", 0.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bridge ledger outbox gauge refresh failed: %s", exc)


def _dead_letter_outbox_row(row_id: int, reason: str) -> None:
    """Archive one outbox row to the dead-letter store — never a silent drop."""
    now = time.time()
    with Session(get_engine()) as session:
        row = session.execute(
            text("SELECT op, entity_id, payload, created_at, attempts, last_error FROM bridge_ledger_outbox WHERE id=:id"),
            {"id": row_id},
        ).first()
        if not row:
            return
        op, entity_id, payload, created_at, attempts, last_error = row
        session.execute(
            text(
                "INSERT INTO bridge_ledger_outbox_dead "
                "(op, entity_id, payload, created_at, attempts, last_error, terminal_reason, archived_at) "
                "VALUES (:op, :eid, :payload, :created_at, :attempts, :last_error, :reason, :archived_at)"
            ),
            {
                "op": op,
                "eid": entity_id,
                "payload": payload,
                "created_at": created_at,
                "attempts": attempts,
                "last_error": last_error,
                "reason": reason[:300],
                "archived_at": now,
            },
        )
        session.execute(text("DELETE FROM bridge_ledger_outbox WHERE id=:id"), {"id": row_id})
        session.commit()
    metrics_registry.increment("bridge_ledger_outbox_dead_letter_total")
    logger.warning(
        "bridge ledger outbox row id=%s op=%s entity=%s archived to dead-letter (%s)",
        row_id,
        op,
        entity_id,
        reason,
    )


def _dead_letter_direct(op: str, entity_id: str, payload: dict[str, Any], reason: str, error: str = "") -> None:
    """Archive an operation that can never succeed — no outbox row at all."""
    try:
        ensure_schema()
    except (ChainDbMissingError, ForeignChainDbError):
        _note_store_unavailable(f"dead-letter {op} {entity_id}")
        return
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    now = time.time()
    try:
        with _LOCK:
            with Session(get_engine()) as session:
                session.execute(
                    text(
                        "INSERT INTO bridge_ledger_outbox_dead "
                        "(op, entity_id, payload, created_at, attempts, last_error, terminal_reason, archived_at) "
                        "VALUES (:op, :eid, :payload, :created_at, 0, :err, :reason, :archived_at)"
                    ),
                    {
                        "op": op,
                        "eid": entity_id,
                        "payload": canonical,
                        "created_at": now,
                        "err": error[:500],
                        "reason": reason[:300],
                        "archived_at": now,
                    },
                )
                session.commit()
        metrics_registry.increment("bridge_ledger_outbox_dead_letter_total")
        metrics_registry.increment("bridge_ledger_outbox_rejected_total")
        _refresh_gauges()
        logger.warning(
            "bridge ledger op %s entity=%s dead-lettered without retry (%s)",
            op,
            entity_id,
            reason,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("bridge ledger dead-letter insert failed op=%s id=%s: %s", op, entity_id, exc)


def park_or_dead_letter(op: str, entity_id: str, payload: dict[str, Any], *, error: str, kind: str, detail: str) -> None:
    """Route one failed ledger write: permanent rejections dead-letter now,
    everything else parks in the outbox for bounded replay (#4881)."""
    if kind == _KIND_PERMANENT:
        _dead_letter_direct(op, entity_id, payload, f"rejected:{detail or 'http 4xx'}", error=error)
    else:
        enqueue(op, entity_id, payload, error=error)


def _bump_row(row_id: int, error: str, attempts: int) -> None:
    nra = time.time() + _backoff_seconds(attempts + 1)
    with Session(get_engine()) as session:
        session.execute(
            text("UPDATE bridge_ledger_outbox SET attempts=attempts+1, last_error=:err, next_retry_at=:nra WHERE id=:id"),
            {"err": error[:500], "nra": nra, "id": row_id},
        )
        session.commit()


def _due_outbox_rows(now: float) -> Any:
    """Due rows for one replay pass; None when the store refused to open."""
    try:
        with Session(get_engine()) as session:
            return session.execute(
                text(
                    "SELECT id, op, entity_id, payload, attempts, created_at FROM bridge_ledger_outbox "
                    "WHERE next_retry_at <= :now ORDER BY created_at LIMIT 50"
                ),
                {"now": now},
            ).all()
    except (ChainDbMissingError, ForeignChainDbError):
        return None


def _replay_outbox_row(
    row_id: int,
    op: str,
    payload_s: str,
    attempts: int,
    created_at: float,
    *,
    bridge_ledger: Any,
    max_attempts: int,
    ttl: int,
    now: float,
) -> str:
    """Process one due outbox row; returns ``delivered``/``dead_lettered``/``retry``."""
    age = now - float(created_at)
    if attempts + 1 > max_attempts or (ttl and age > ttl):
        reason = "max_attempts" if attempts + 1 > max_attempts else "ttl_exceeded"
        _dead_letter_outbox_row(row_id, reason)
        return "dead_lettered"
    try:
        payload = json.loads(payload_s)
        ok, kind, detail = _replay(op, payload, bridge_ledger)
    except Exception as exc:  # noqa: BLE001
        _bump_row(row_id, str(exc), attempts)
        return "retry"
    if ok:
        with Session(get_engine()) as session:
            session.execute(text("DELETE FROM bridge_ledger_outbox WHERE id=:id"), {"id": row_id})
            session.commit()
        metrics_registry.increment("bridge_ledger_outbox_delivered_total")
        return "delivered"
    if kind == _KIND_PERMANENT:
        metrics_registry.increment("bridge_ledger_outbox_rejected_total")
        _dead_letter_outbox_row(row_id, f"rejected:{detail or 'http 4xx'}")
        return "dead_lettered"
    _bump_row(row_id, detail or "ledger request failed", attempts)
    return "retry"


def retry_bridge_ledger_outbox(deadline: float | None = None) -> int:
    """Replay parked ledger writes; returns count delivered successfully.

    Transient failures back off and retry; permanent rejections and
    attempts/TTL exhaustion archive to ``bridge_ledger_outbox_dead`` — a
    ledger write is never silently dropped (#4881).

    ``deadline`` is a ``time.monotonic()`` budget the caller derives from
    the finalizer pass deadline (and the replay's own sub-timeout): the loop
    stops between rows once it passes, leaving the rest parked for the next
    pass — during a ledger outage each row can burn a full request timeout,
    so an unbounded 50-row pass would starve the value-moving finalizer it
    shares (#4881 respin — validator operational-bounds).
    """
    if not _armed():
        return 0
    try:
        ensure_schema()
    except (ChainDbMissingError, ForeignChainDbError):
        _note_store_unavailable("retry")
        return 0
    if deadline is not None and time.monotonic() >= deadline:
        return 0
    from . import bridge_ledger

    max_attempts = max(1, int(getattr(settings, "bridge_ledger_outbox_max_attempts", 25)))
    ttl = max(0, int(getattr(settings, "bridge_ledger_outbox_ttl_seconds", 86400)))
    now = time.time()
    rows = _due_outbox_rows(now)
    if rows is None:
        _note_store_unavailable("retry")
        return 0
    delivered = 0
    deferred = 0
    with _LOCK:
        for idx, (row_id, op, _entity_id, payload_s, attempts, created_at) in enumerate(rows):
            if deadline is not None and time.monotonic() >= deadline:
                deferred = len(rows) - idx
                break
            outcome = _replay_outbox_row(
                row_id,
                op,
                payload_s,
                attempts,
                created_at,
                bridge_ledger=bridge_ledger,
                max_attempts=max_attempts,
                ttl=ttl,
                now=now,
            )
            if outcome == "delivered":
                delivered += 1
        _refresh_gauges()
    if deferred:
        logger.info("bridge ledger outbox replay hit its deadline; %s rows deferred to next pass", deferred)
    if delivered:
        logger.info("bridge ledger outbox delivered %s rows", delivered)
    return delivered


def _replay(op: str, payload: dict[str, Any], bridge_ledger: Any) -> tuple[bool, str, str]:
    """Replay one parked op; returns (delivered, kind, detail)."""
    if op == _OP_REGISTER_TRANSFER:
        response, kind, detail = bridge_ledger._request_status(  # noqa: SLF001
            "POST", "/rpc/bridge/ledger/register", json=payload
        )
        return response is not None, kind, detail
    if op == _OP_REGISTER_SWAP:
        response, kind, detail = bridge_ledger._request_status(  # noqa: SLF001
            "POST", "/rpc/bridge/ledger/swap/register", json=payload
        )
        return response is not None, kind, detail
    if op == _OP_WRITE_STATUS:
        transfer_id = str(payload.get("transfer_id", ""))
        if not transfer_id:
            return False, _KIND_PERMANENT, "missing transfer_id"
        body = {k: v for k, v in payload.items() if k != "transfer_id"}
        response, kind, detail = bridge_ledger._request_status(  # noqa: SLF001
            "POST",
            f"/rpc/bridge/ledger/{quote(transfer_id, safe='')}/status",
            json=body,
        )
        return response is not None, kind, detail
    logger.warning("unknown bridge ledger outbox op %s", op)
    return False, _KIND_PERMANENT, f"unknown op {op}"


def list_dead_letters(limit: int = 200) -> list[dict[str, Any]]:
    """Read-only inspect of the dead-letter store, newest archive first.

    Includes the resolution state — ``resolved``/``resolution``/
    ``resolution_reason`` — so an operator can tell pending dead letters
    from deliberately written-off ones without raw sqlite.
    """
    ensure_schema()
    limit = max(1, min(int(limit), 1000))
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                "SELECT id, op, entity_id, payload, created_at, attempts, last_error, terminal_reason, archived_at, "
                "resolved_at, resolution, resolution_reason "
                "FROM bridge_ledger_outbox_dead ORDER BY archived_at DESC LIMIT :limit"
            ),
            {"limit": limit},
        ).all()
    return [
        {
            "id": dead_id,
            "op": op,
            "entity_id": entity_id,
            "payload": json.loads(payload),
            "created_at": created_at,
            "attempts": attempts,
            "last_error": last_error,
            "terminal_reason": terminal_reason,
            "archived_at": archived_at,
            "resolved_at": resolved_at,
            "resolution": resolution,
            "resolution_reason": resolution_reason,
            "resolved": resolved_at is not None,
        }
        for dead_id, op, entity_id, payload, created_at, attempts, last_error, terminal_reason, archived_at, resolved_at, resolution, resolution_reason in rows
    ]


def requeue_dead_letter(dead_id: int, *, confirm: bool = False) -> dict[str, Any]:
    """Deliberately return one dead-lettered op to the outbox (#4881).

    Requires ``confirm=True`` — the operator's explicit acknowledgement.
    The row goes back to ``bridge_ledger_outbox`` with a fresh attempts/TTL
    clock and is delivered only by the normal ``retry_bridge_ledger_outbox``
    replay path; this function performs no ledger I/O itself. Every requeue
    is logged and counted — the audit trail is the dead-letter row's
    ``terminal_reason`` carried into the outbox ``last_error``.
    """
    if not confirm:
        raise ValueError("requeue_dead_letter requires confirm=True — dead-letter recovery must be deliberate")
    ensure_schema()
    now = time.time()
    with _LOCK:
        with Session(get_engine()) as session:
            row = session.execute(
                text(
                    "SELECT op, entity_id, payload, created_at, terminal_reason, resolved_at, resolution "
                    "FROM bridge_ledger_outbox_dead WHERE id=:id"
                ),
                {"id": dead_id},
            ).first()
            if row is None:
                raise KeyError(f"no dead-letter row id={dead_id}")
            op, entity_id, payload, _created_at, terminal_reason, resolved_at, resolution = row
            if resolved_at is not None:
                raise ValueError(
                    f"dead-letter id={dead_id} already resolved ({resolution}) — a written-off row is terminal; "
                    "requeue refused"
                )
            session.execute(text("DELETE FROM bridge_ledger_outbox_dead WHERE id=:id"), {"id": dead_id})
            session.execute(
                text(
                    "INSERT INTO bridge_ledger_outbox "
                    "(op, entity_id, payload, created_at, attempts, last_error, next_retry_at) "
                    "VALUES (:op, :eid, :payload, :created_at, 0, :err, :nra) "
                    "ON CONFLICT(op, entity_id) DO UPDATE SET "
                    "payload=excluded.payload, attempts=0, last_error=excluded.last_error, "
                    "created_at=excluded.created_at, next_retry_at=excluded.next_retry_at"
                ),
                {
                    "op": op,
                    "eid": entity_id,
                    "payload": payload,
                    "created_at": now,
                    "err": f"operator_requeue (was {terminal_reason})"[:500],
                    "nra": now,
                },
            )
            session.commit()
    metrics_registry.increment("bridge_ledger_outbox_requeued_total")
    _refresh_gauges()
    logger.warning(
        "bridge ledger dead-letter id=%s op=%s entity=%s requeued by operator (was %s)",
        dead_id,
        op,
        entity_id,
        terminal_reason,
    )
    return {"id": dead_id, "op": op, "entity_id": entity_id, "terminal_reason": terminal_reason, "requeued": True}


def resolve_dead_letter(
    dead_id: int,
    *,
    resolution: str = "write_off",
    reason: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Deliberately resolve a dead-lettered op WITHOUT replaying it (#4881).

    ``write_off`` is the terminal acknowledgement for a dead letter that is
    a confirmed non-event — e.g. a monotonic-400 the ledger rejected because
    a newer status already landed, where requeueing can only dead-letter
    the same row again. The row STAYS in ``bridge_ledger_outbox_dead`` with
    ``resolved_at``/``resolution``/``resolution_reason`` stamped, so the
    audit trail and payload survive; only unresolved rows count toward
    ``bridge_ledger_outbox_dead_pending``. Requeue of a resolved row is
    refused — resolution is terminal by design.

    Requires ``confirm=True`` — same deliberate-operator contract as
    ``requeue_dead_letter``.
    """
    if not confirm:
        raise ValueError("resolve_dead_letter requires confirm=True — dead-letter resolution must be deliberate")
    if resolution != "write_off":
        raise ValueError(f"unknown resolution '{resolution}' — supported: write_off")
    ensure_schema()
    now = time.time()
    with _LOCK:
        with Session(get_engine()) as session:
            row = session.execute(
                text("SELECT op, entity_id, terminal_reason, resolved_at FROM bridge_ledger_outbox_dead WHERE id=:id"),
                {"id": dead_id},
            ).first()
            if row is None:
                raise KeyError(f"no dead-letter row id={dead_id}")
            op, entity_id, terminal_reason, resolved_at = row
            if resolved_at is not None:
                raise ValueError(f"dead-letter id={dead_id} is already resolved — resolution is terminal")
            session.execute(
                text(
                    "UPDATE bridge_ledger_outbox_dead "
                    "SET resolved_at=:now, resolution='write_off', resolution_reason=:reason WHERE id=:id"
                ),
                {"now": now, "reason": reason[:500], "id": dead_id},
            )
            session.commit()
    metrics_registry.increment("bridge_ledger_outbox_dead_resolved_total")
    _refresh_gauges()
    logger.warning(
        "bridge ledger dead-letter id=%s op=%s entity=%s written off by operator (was %s): %s",
        dead_id,
        op,
        entity_id,
        terminal_reason,
        reason[:200],
    )
    return {
        "id": dead_id,
        "op": op,
        "entity_id": entity_id,
        "terminal_reason": terminal_reason,
        "resolution": "write_off",
        "resolved": True,
    }


def _status_write_payload_from_record(record: Any) -> dict[str, Any]:
    """The ``write_status`` outbox payload for a local transfer row — the
    exact shape ``bridge_ledger.write_status`` parks on failure."""
    return {
        "transfer_id": record.transfer_id,
        "status": record.status,
        "target_tx_hash": record.target_tx_hash,
        "proof_hash": record.proof_hash,
        "confirm_time": record.confirm_time.isoformat() if record.confirm_time else None,
    }


def _status_entity_id(record: Any) -> str:
    """Same dedupe key ``bridge_ledger.write_status`` uses."""
    return f"{record.transfer_id}:{record.status}:{record.target_tx_hash or ''}"


def _anchors_need_write(record: Any, ledger_row: dict[str, Any]) -> bool:
    """True when the local row carries proof anchors the ledger lacks.

    The monotonic status endpoint treats a same-status write as an
    idempotent no-op that still fills ``target_tx_hash``/``proof_hash``/
    ``confirm_time`` — so re-parking the writeback repairs anchor drift
    without being able to regress status. Only fields the LOCAL row
    actually holds count: a ledger-ahead anchor is never overwritten.
    """
    for field in ("target_tx_hash", "proof_hash", "confirm_time"):
        local_value = getattr(record, field, None)
        if local_value is None:
            continue
        local_text = local_value.isoformat() if isinstance(local_value, datetime) else str(local_value)
        if str(ledger_row.get(field) or "") != local_text:
            return True
    return False


def _ledger_row(response: Any, key: str) -> dict[str, Any] | None:
    """Parse ``{"<key>": {...}}`` out of a ledger GET; None when unreadable."""
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        return None
    row = data.get(key) if isinstance(data, dict) else None
    return row if isinstance(row, dict) else None


def _pull_back_ledger_status(engine: Any, record: Any, ledger_row: dict[str, Any]) -> bool:
    """Mirror a ledger-ahead status onto the local row (#4954).

    The shared ledger is the mesh-wide relay record; when it ranks ahead
    of the local write-through cache the local row is stale — repair it
    in place so status reads, pending lists and refund inputs see the
    truth without waiting for a refund attempt to reconcile it.

    ``failed`` is never pulled back: the target-side terminal state must
    leave the source row refundable through the normal refund path. The
    ledger row must name the same source/target pair, and the rank is
    re-checked inside the write transaction so a local row that reached
    a terminal state concurrently (e.g. a just-committed refund) is
    never overwritten.
    """
    ledger_status = str(ledger_row.get("status") or "")
    if ledger_status == "failed":
        return False
    if str(ledger_row.get("source_chain") or "") != str(getattr(record, "source_chain", "") or "") or str(
        ledger_row.get("target_chain") or ""
    ) != str(getattr(record, "target_chain", "") or ""):
        return False
    from ..base_models import CrossChainTransfer
    from .bridge_transfer_reconcile import _parse_iso8601

    with Session(engine) as session:
        fresh = session.get(CrossChainTransfer, record.transfer_id)
        if fresh is None:
            return False
        if _STATUS_RANK.get(ledger_status, -1) <= _STATUS_RANK.get(str(fresh.status or ""), -1):
            return False
        fresh.status = ledger_status
        for field in ("target_tx_hash", "proof_hash", "confirm_time"):
            value = ledger_row.get(field)
            if field == "confirm_time":
                parsed = _parse_iso8601(value)
                if parsed is not None and getattr(fresh, field) is None:
                    setattr(fresh, field, parsed)
            elif value is not None and getattr(fresh, field) is None:
                setattr(fresh, field, value)
        session.add(fresh)
        session.commit()
    return True


def _reconcile_transfer(report: dict[str, Any], bridge_ledger: Any, engine: Any, record: Any) -> None:
    """One transfer's status/proof-aware ledger read-back (#4881 respin).

    - 404 → the register never landed: re-park ``register_transfer``.
    - ledger rank BEHIND local → the status writeback was lost: re-park
      ``write_status`` with the local status + proof anchors (the ledger's
      monotonic endpoint makes the replay safe — it can only advance or
      no-op, never regress).
    - equal rank with missing/differing local anchors → same write_status
      replay back-fills them.
    - ledger rank AHEAD → the local row is a stale cache: repair it in
      place from the ledger row (#4954, reported ``local_status_repaired``)
      unless the ledger status is ``failed`` — the source row must stay
      refundable — which stays reported ``ledger_ahead``.
    - unreachable/5xx/unparseable → counted ``unreachable``, never acted on.
    """
    response, kind, detail = bridge_ledger._request_status(  # noqa: SLF001
        "GET", f"/rpc/bridge/ledger/{quote(record.transfer_id, safe='')}"
    )
    if response is None:
        if kind == _KIND_TRANSIENT and detail == "http 404":
            enqueue(
                _OP_REGISTER_TRANSFER,
                record.transfer_id,
                transfer_payload_from_record(record),
                error="reconcile: missing from shared ledger",
            )
            report["reregistered"].append(record.transfer_id)
        else:
            report["unreachable"] += 1
            report["ledger_reachable"] = False
        return
    ledger_row = _ledger_row(response, "transfer")
    if ledger_row is None:
        report["unreachable"] += 1
        report["ledger_reachable"] = False
        return
    local_rank = _STATUS_RANK.get(str(record.status or ""), -1)
    ledger_rank = _STATUS_RANK.get(str(ledger_row.get("status") or ""), -1)
    if ledger_rank > local_rank:
        if _pull_back_ledger_status(engine, record, ledger_row):
            report["local_status_repaired"].append(record.transfer_id)
        else:
            report["ledger_ahead"].append(record.transfer_id)
        return
    if ledger_rank < local_rank or _anchors_need_write(record, ledger_row):
        enqueue(
            _OP_WRITE_STATUS,
            _status_entity_id(record),
            _status_write_payload_from_record(record),
            error="reconcile: ledger status/proof behind local row",
        )
        report["status_repaired"].append(record.transfer_id)
        return
    report["in_sync"] += 1


def _reconcile_swap(report: dict[str, Any], bridge_ledger: Any, record: Any) -> None:
    """One swap's ledger read-back.

    Swap rows carry intake-time quote metadata only — live status is always
    re-derived from the linked transfer and there is no swap status
    writeback to repair, so drift is REPORTED (``swap_drift``), never
    actioned. A definitive 404 still re-parks the register.
    """
    response, kind, detail = bridge_ledger._request_status(  # noqa: SLF001
        "GET", f"/rpc/bridge/ledger/swap/{quote(record.swap_id, safe='')}"
    )
    if response is None:
        if kind == _KIND_TRANSIENT and detail == "http 404":
            enqueue(
                _OP_REGISTER_SWAP,
                record.swap_id,
                swap_payload_from_record(record),
                error="reconcile: missing from shared ledger",
            )
            report["reregistered"].append(record.swap_id)
        else:
            report["unreachable"] += 1
            report["ledger_reachable"] = False
        return
    ledger_row = _ledger_row(response, "swap")
    if ledger_row is None:
        report["unreachable"] += 1
        report["ledger_reachable"] = False
        return
    if str(ledger_row.get("status") or "") != str(record.status or ""):
        report["swap_drift"].append(record.swap_id)
    else:
        report["in_sync"] += 1


def _sweep_stopped(report: dict[str, Any], processed: int, limit: int, deadline: float) -> bool:
    """True when the reconcile pass hit its row cap or wall-clock deadline."""
    expired = time.monotonic() >= deadline
    if processed >= limit or expired:
        report["truncated"] = True
        report["deadline_hit"] = expired
        return True
    return False


def _reconcile_chain(
    report: dict[str, Any],
    bridge_ledger: Any,
    engine: Any,
    limit: int,
    deadline: float,
    seen_transfers: set[str],
    seen_swaps: set[str],
    processed: int,
) -> int:
    """Sweep one chain's local store; returns the updated ``processed`` count.

    Rows are deduplicated across chains by id — the same transfer can be
    visible from several chain stores' perspectives, but it is reconciled
    once. ``limit``/``deadline`` stops are reported on ``report``.
    """
    from ..base_models import CrossChainSwap, CrossChainTransfer

    with Session(engine) as session:
        transfers = session.exec(select(CrossChainTransfer).order_by(CrossChainTransfer.transfer_id).limit(limit + 1)).all()
        swaps = session.exec(select(CrossChainSwap).order_by(CrossChainSwap.swap_id).limit(limit + 1)).all()
    if len(transfers) > limit or len(swaps) > limit:
        report["truncated"] = True
    for record in transfers[:limit]:
        if _sweep_stopped(report, processed, limit, deadline):
            return processed
        if record.transfer_id in seen_transfers:
            continue
        seen_transfers.add(record.transfer_id)
        report["checked_transfers"] += 1
        processed += 1
        _reconcile_transfer(report, bridge_ledger, engine, record)
    for swap_record in swaps[:limit]:
        if _sweep_stopped(report, processed, limit, deadline):
            return processed
        if swap_record.swap_id in seen_swaps:
            continue
        seen_swaps.add(swap_record.swap_id)
        report["checked_swaps"] += 1
        processed += 1
        _reconcile_swap(report, bridge_ledger, swap_record)
    return processed


def reconcile_bridge_ledger(
    limit: int = _RECONCILE_DEFAULT_LIMIT,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Compare EVERY known chain's local bridge rows against the shared ledger.

    Multi-chain coverage (#4881 respin): bridge rows live in the store of
    their ``source_chain`` — intake writes through ``_session_for(source_chain)``
    — so reconciliation iterates ``known_chain_ids()`` (supported +
    bridge-supported + default) and opens each store FAIL-CLOSED: a missing
    or undeclared ``chain.db`` lands in ``chains_skipped``, never
    materialized, and its rows simply cannot exist locally anyway.

    Status/proof-aware (#4881 respin): presence is not sync. Transfers are
    compared by monotonic rank and proof anchors — a ledger behind the local
    row gets its ``write_status`` re-parked, a ledger ahead repairs the
    stale local row in place (#4954, ``local_status_repaired``; ``failed``
    stays ``ledger_ahead`` so the source row remains refundable). Swaps
    compare stored status for drift reporting only (no swap writeback
    exists).

    Bounded (#4881 respin): ``limit`` is hard-capped and the pass carries a
    wall-clock ``timeout_seconds`` deadline checked between chains and
    between rows — ``truncated``/``deadline_hit`` report an incomplete
    sweep honestly instead of pinning a worker for ~40 minutes of 5s
    reads. Definitive-404 rows are re-parked; unreachable rows are counted
    and never acted on; dead letters are counted (unresolved separately),
    never auto-requeued — recovery stays a deliberate operator act.
    """
    from . import bridge_ledger
    from ..chain_isolation_metrics import known_chain_ids

    ensure_schema()
    limit = max(1, min(int(limit), _RECONCILE_MAX_LIMIT))
    timeout = _RECONCILE_DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    timeout = min(max(timeout, _RECONCILE_MIN_TIMEOUT_SECONDS), _RECONCILE_MAX_TIMEOUT_SECONDS)
    deadline = time.monotonic() + timeout

    report: dict[str, Any] = {
        "checked_transfers": 0,
        "checked_swaps": 0,
        "chains_checked": [],
        "chains_skipped": [],
        "in_sync": 0,
        "reregistered": [],
        "status_repaired": [],
        "local_status_repaired": [],
        "ledger_ahead": [],
        "swap_drift": [],
        "unreachable": 0,
        "dead_letters": 0,
        "dead_letters_unresolved": 0,
        "ledger_reachable": True,
        "truncated": False,
        "deadline_hit": False,
        "limit": limit,
        "timeout_seconds": timeout,
    }

    seen_transfers: set[str] = set()
    seen_swaps: set[str] = set()
    processed = 0

    for chain_id in sorted(known_chain_ids()):
        if _sweep_stopped(report, processed, limit, deadline):
            break
        try:
            engine = get_engine(chain_id)
            processed = _reconcile_chain(
                report,
                bridge_ledger,
                engine,
                limit,
                deadline,
                seen_transfers,
                seen_swaps,
                processed,
            )
        except (ChainDbMissingError, ForeignChainDbError, OSError) as exc:
            report["chains_skipped"].append(chain_id)
            logger.info("bridge ledger reconcile: chain %s store unavailable (%s) — skipped", chain_id, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            report["chains_skipped"].append(chain_id)
            logger.warning("bridge ledger reconcile: chain %s store unreadable (%s) — skipped", chain_id, exc)
            continue
        report["chains_checked"].append(chain_id)
        if report["truncated"]:
            break
    try:
        dead_rows = list_dead_letters(limit=1000)
        report["dead_letters"] = len(dead_rows)
        report["dead_letters_unresolved"] = sum(1 for row in dead_rows if not row.get("resolved"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("reconcile dead-letter count failed: %s", exc)
    logger.info(
        "bridge ledger reconcile: %s transfers, %s swaps across %s chains checked "
        "(%s in sync, %s re-registered, %s status-repaired, %s local-repaired, "
        "%s ledger-ahead, %s unreachable, %s/%s dead-lettered, truncated=%s)",
        report["checked_transfers"],
        report["checked_swaps"],
        len(report["chains_checked"]),
        report["in_sync"],
        len(report["reregistered"]),
        len(report["status_repaired"]),
        len(report["local_status_repaired"]),
        len(report["ledger_ahead"]),
        report["unreachable"],
        report["dead_letters_unresolved"],
        report["dead_letters"],
        report["truncated"],
    )
    return report


def transfer_payload_from_record(record: Any) -> dict[str, Any]:
    return {
        "transfer_id": record.transfer_id,
        "source_chain": record.source_chain,
        "target_chain": record.target_chain,
        "sender": record.sender,
        "recipient": record.recipient,
        "amount": record.amount,
        "asset": record.asset,
        "status": record.status,
        "source_tx_hash": record.source_tx_hash,
        "lock_time": record.lock_time.isoformat() if record.lock_time else None,
        "release_amount": record.release_amount,
    }


def swap_payload_from_record(record: Any) -> dict[str, Any]:
    return {
        "swap_id": record.swap_id,
        "transfer_id": record.transfer_id,
        "chain_id": record.chain_id,
        "from_chain": record.from_chain,
        "to_chain": record.to_chain,
        "from_token": record.from_token,
        "to_token": record.to_token,
        "amount": record.amount,
        "amount_units": record.amount_units,
        "expected_amount": record.expected_amount,
        "min_amount": record.min_amount,
        "rate": record.rate,
        "total_fees": record.total_fees,
        "slippage_tolerance": record.slippage_tolerance,
        "user_address": record.user_address,
        "recipient": record.recipient,
        "status": record.status,
        "error": record.error,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "completed_at": record.completed_at.isoformat() if record.completed_at else None,
    }
