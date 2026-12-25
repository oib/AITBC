import asyncio
import functools
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI
from sqlalchemy import func

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import TaskRegistry
from aitbc.db import get_db_session, init_db
from aitbc.models import CoinRequest, CoinRequestStatus

from . import state
from .blocking import shutdown_io_executor

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
try:
    import httpx

    _OPS_ERRORS = _OPS_ERRORS + (httpx.HTTPError,)
except ImportError:
    pass
try:
    from sqlalchemy.exc import SQLAlchemyError

    _OPS_ERRORS += (SQLAlchemyError,)
except ImportError:
    pass

_ops_error_types_cache: tuple[type[Exception], ...] | None = None


def _ops_error_types() -> tuple[type[Exception], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the lifespan lazy-imports the optional client) —
    resolving the type here keeps the redis-py stack out of this module's
    import graph (#3884). Import failure degrades to the base tuple.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (RedisError,)
    return _ops_error_types_cache


_task_registry = TaskRegistry()


def _sanitize_url(url: str) -> str:
    """Remove credentials from a URL before logging (same convention as aitbc_chain)."""
    from urllib.parse import urlparse, urlunparse

    try:
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            netloc = f"{parsed.hostname or ''}"
            if parsed.port:
                netloc += f":{parsed.port}"
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except _ops_error_types():
        pass
    return url


def sweep_expired_coin_requests(session) -> int:
    """Expire every unexecuted request whose ``expires_at`` has passed.

    ``expires_at`` bounds how long a request stays executable — one hour
    for automatic approvals (#5253), 24 hours for rows waiting on an
    operator. Pending rows wait for an operator, approved rows for
    ``/execute``. Rows that already carry a ``transaction_hash`` (paid or
    mid-claim) are left alone: expiry must never rewrite the record of a
    payment that happened or is reconciling (#1579). Returns the count.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    expired_requests = (
        session.query(CoinRequest)
        .filter(
            CoinRequest.status.in_([CoinRequestStatus.PENDING, CoinRequestStatus.APPROVED]),
            # julianday(): expires_at mixes ORM ' ' and legacy WS 'T' encodings
            # under TEXT compare (#3403).
            func.julianday(CoinRequest.expires_at) < func.julianday(now),
            CoinRequest.transaction_hash.is_(None),
        )
        .all()
    )
    for req in expired_requests:
        req.status = CoinRequestStatus.EXPIRED
        existing_log = req.audit_log or ""
        req.audit_log = f"{existing_log} | Auto-expired at {now.isoformat()}"
        logger.info("Expired request %s from %s", req.id, req.sender)
    return len(expired_requests)


def purge_terminal_coin_requests(session, *, retention_days: int | None = None) -> int:
    """Delete terminal coin-request rows older than the retention window (#3414).

    Terminal = REJECTED / EXPIRED / FAILED — states that can never execute
    or pay again. Rows carrying a ``transaction_hash`` are NEVER touched:
    that column is the payment record (paid or mid-claim) and the ledger
    must keep it. ``COIN_REQUEST_RETENTION_DAYS`` sets the window
    (default 30); ``0`` disables the purge.
    """
    days = retention_days
    if days is None:
        raw = os.getenv("COIN_REQUEST_RETENTION_DAYS", "")
        try:
            days = int(raw) if raw.strip() else 30
        except ValueError:
            logger.warning("COIN_REQUEST_RETENTION_DAYS=%r is not an integer; using 30", raw)
            days = 30
    if days <= 0:
        return 0
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    deleted: int = (
        session.query(CoinRequest)
        .filter(
            CoinRequest.status.in_([CoinRequestStatus.REJECTED, CoinRequestStatus.EXPIRED, CoinRequestStatus.FAILED]),
            CoinRequest.created_at < cutoff,
            CoinRequest.transaction_hash.is_(None),
        )
        .delete(synchronize_session=False)
    )
    if deleted:
        logger.info("Purged %s terminal coin requests older than %s days", deleted, days)
    return deleted


def _expire_old_requests_once() -> tuple[int, int]:
    """Synchronous DB leg of ``expire_old_requests`` — runs via to_thread.

    The same hourly pass also trims persisted consensus history to its
    bounded window (#3829) — separate try so a consensus-store failure
    cannot roll back the coin-request expire/purge above.
    """
    with get_db_session() as session:
        expired = sweep_expired_coin_requests(session)
        purged = purge_terminal_coin_requests(session)
    try:
        from .storage.consensus_store import ConsensusStore

        ConsensusStore().purge_history()
    except _ops_error_types() as e:
        logger.error("Error purging old consensus history: %s", e)
    return expired, purged


async def expire_old_requests() -> None:
    """Background task to expire coin requests past their ``expires_at``.

    Moved from hermes_service.main.expire_old_requests in v0.5.9 §3; the
    cutoff is the per-request TTL, not a flat 30 days (#1579). The SQLite
    session work runs off the event loop (#3467) — an hourly blocking
    query must not stall every endpoint. The same pass purges terminal
    rows past the retention window (#3414).
    """
    while True:
        try:
            expired, purged = await asyncio.to_thread(_expire_old_requests_once)
            if expired:
                logger.info("Expired %s coin requests past their TTL", expired)
            if purged:
                logger.info("Purged %s terminal coin requests past retention", purged)
        except _ops_error_types() as e:
            logger.error("Error expiring old requests: %s", e)
        # #3881: same hourly cadence evicts agent_inboxes keys for
        # receiver_ids that never connected — in-memory, no DB leg needed.
        try:
            from .websocket import get_connection_manager

            evicted = get_connection_manager().sweep_stale_inboxes()
            if evicted:
                logger.info("Swept %s stale agent inbox key(s)", evicted)
        except _OPS_ERRORS as e:
            logger.error("Error sweeping stale agent inboxes: %s", e)
        await asyncio.sleep(3600)


# #3456: sweep passes run via ``asyncio.to_thread`` — cancelling the asyncio
# task does NOT stop the worker thread, so a pass can outlive shutdown and
# keep submitting chain refunds while lifespan closes ``state.escrow_rpc``.
# Every sweep entry point registers its worker thread here; shutdown joins
# the set (bounded) before touching the client.
_SWEEP_THREADS: set[threading.Thread] = set()
_SWEEP_THREADS_LOCK = threading.Lock()
_SWEEP_JOIN_TIMEOUT_SECONDS = 5.0


def _sweep_thread[**SweepFnP, SweepFnR](fn: Callable[SweepFnP, SweepFnR]) -> Callable[SweepFnP, SweepFnR]:
    """Register the calling worker thread for the duration of a sweep pass."""

    @functools.wraps(fn)
    def wrapper(*args: SweepFnP.args, **kwargs: SweepFnP.kwargs) -> SweepFnR:
        thread = threading.current_thread()
        with _SWEEP_THREADS_LOCK:
            _SWEEP_THREADS.add(thread)
        try:
            return fn(*args, **kwargs)
        finally:
            with _SWEEP_THREADS_LOCK:
                _SWEEP_THREADS.discard(thread)

    return wrapper


def _join_sweep_threads(timeout: float = _SWEEP_JOIN_TIMEOUT_SECONDS) -> None:
    """Wait (bounded) for in-flight sweep worker threads before client close."""
    deadline = time.monotonic() + timeout
    while True:
        with _SWEEP_THREADS_LOCK:
            alive = [t for t in _SWEEP_THREADS if t.is_alive()]
        if not alive:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                "Sweep worker thread(s) still running at shutdown after %.1fs — "
                "closing the escrow client underneath them (#3456)",
                timeout,
            )
            return
        for thread in alive:
            thread.join(timeout=remaining)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break


_ESCROW_RPC_UNSET = object()


def _escrow_refund_submitter(entry: Any, rpc: Any = _ESCROW_RPC_UNSET) -> Any:
    """Return a chain refund submitter for escrows that locked on-chain.

    Bookkeeping-only escrows (no ``tx_hash_lock``) get no submitter so their
    refund stays off-chain. ``rpc`` is the client captured at pass start —
    never re-read from ``state`` mid-pass (#3456); the default sentinel keeps
    the legacy single-argument callers reading ``state.escrow_rpc``.
    """
    client = state.escrow_rpc if rpc is _ESCROW_RPC_UNSET else rpc
    if client is None or not entry.tx_hash_lock:
        return None
    from .services.chain_escrow import make_refund_submitter

    return make_refund_submitter(client, entry.task_id, reason="expired", entry=entry)


def _refund_submitter_factory(rpc: Any) -> Any:
    """``refund_submitter_for`` callable bound to this pass's captured client."""
    return lambda entry: _escrow_refund_submitter(entry, rpc)


# #3085: an attested escrow whose release keeps failing is deferred from the
# expire refund (it stays LOCKED and the sweep retries), but it is NOT
# silently stranded — after this many failed release attempts the row is
# flagged ``unpaid_work_review`` so the operator path sees it.
_ATTESTATION_RELEASE_FLAG_AFTER = 5

# #3455: same shape for the probe leg itself — an expired escrow whose
# attestation probe keeps failing has its refund deferred every sweep,
# indefinitely. After this many consecutive failures the row is flagged
# ``unpaid_work_review`` with an ERROR log and a metric; the refund is still
# never submitted on an unknown answer.
_ATTESTATION_PROBE_FLAG_AFTER = 5


def _note_attestation_probe_failure(mgr: Any, entry: Any) -> None:
    """Count a consecutive attestation-probe failure; flag at the threshold (#3455).

    An unknown probe answer defers the refund every sweep, so a permanently
    unreadable probe would strand the buyer's AIT with nobody told. After
    ``_ATTESTATION_PROBE_FLAG_AFTER`` consecutive failures the row is stamped
    ``unpaid_work_review=attestation_probe_failing`` with an ERROR log and a
    metric — the refund is still never submitted on an unknown answer.
    """
    try:
        probe_failures = int(entry.metadata.get("attestation_probe_failures") or 0) + 1
    except (TypeError, ValueError):
        probe_failures = 1
    entry.metadata["attestation_probe_failures"] = probe_failures
    if probe_failures >= _ATTESTATION_PROBE_FLAG_AFTER:
        entry.metadata["unpaid_work_review"] = "attestation_probe_failing"
        entry.metadata["unpaid_work_flagged_at"] = time.time()
        logger.error(
            "UNPAID-WORK-RISK: escrow %s (task %s) attestation probe has failed %d "
            "consecutive sweeps — refund stays deferred, operator review required (#3455)",
            entry.escrow_id,
            entry.task_id,
            probe_failures,
        )
    else:
        logger.debug("Attestation probe failed for escrow %s", entry.escrow_id, exc_info=True)
    try:
        from .monitoring.prometheus_metrics import performance_monitor

        performance_monitor.registry.counter(
            "escrow_attestation_probe_failures_total",
            "Attestation probe failures deferring escrow refunds",
        ).inc()
    # metrics must never break the sweep
    except Exception:  # noqa: BLE001
        logger.debug("Attestation probe-failure metric increment failed", exc_info=True)
    mgr.persist_entry(entry)


def _clear_attestation_probe_failures(mgr: Any, entry: Any) -> None:
    """Reset the consecutive-failure streak after a successful probe (#3455).

    A self-healed probe also clears its own ``attestation_probe_failing``
    review flag; a flag stamped for a different cause is left alone.
    """
    if entry.metadata.pop("attestation_probe_failures", None) is None:
        return
    if entry.metadata.get("unpaid_work_review") == "attestation_probe_failing":
        entry.metadata.pop("unpaid_work_review", None)
        entry.metadata.pop("unpaid_work_flagged_at", None)
    mgr.persist_entry(entry)


@dataclass(frozen=True)
class AttestationPassResult:
    """Outcome of one attestation release pass (#3085).

    ``attested`` maps ``task_id -> job_tx_hash`` for every candidate where a
    usable sealed attestation was verified this pass — released or not — so
    the expire path can tell "never attested" from "attested but the release
    failed this pass" and never refund either shape.

    ``probe_failed`` holds ``task_id``s whose chain probe could not answer
    (unknown, never "no attestation") — the expire path defers their refund
    one sweep so an unreadable ``/rpc/transactions`` cannot coincide with a
    successful refund POST in the same pass.

    ``released`` lists ``task_id``s whose escrow released this pass — the
    caller settles their load-balancer assignments back on the event
    loop (#3477); this pass itself runs in a worker thread.
    """

    attested: dict[str, str]
    probe_failed: frozenset[str]
    released: tuple[str, ...] = ()


def _lock_seal_position(client: Any, entry: Any) -> tuple[tuple[int, int] | None, bool]:
    """``(position, dead)`` for an escrow row's lock tx (#3382).

    ``position`` is the lock's ``(block_height, transaction_id)`` seal order
    — the ``not_before`` bound attestation matching must postdate. ``dead``
    is True only when the chain proves the lock can never seal (absent /
    rejected / failed): no attestation can postdate it, so the expire path
    may refund without deferral. ``(None, False)`` is pending-or-unknown —
    callers defer, never release or refund on an unproven order.
    """
    from .services.attestation import chain_position

    try:
        probe = client.transaction_probe(entry.tx_hash_lock, entry.chain_id)
    # probe failure is unknown, never "before"
    except Exception:  # noqa: BLE001
        probe = None
    pos = chain_position(probe)
    if pos is not None:
        return pos, False
    dead = isinstance(probe, dict) and (
        probe.get("status") == "absent"
        or probe.get("state") == "absent"
        or (probe.get("state") != "pending" and str(probe.get("status") or "").lower() in ("rejected", "failed"))
    )
    return None, dead


_ATTESTATION_CLIENT_UNSET = object()


def _entry_agreed_units(entry: Any) -> int:
    """Agreed price in chain units for a paid task, capped by its escrow lock.

    Quote-negotiated tasks lock the buyer's max price, not the provider's
    accepted quote. A buyer-signed ``task_accept`` observed by the coordinator
    records the provider-signed quote in metadata; without that durable proof
    the old lock amount remains the conservative agreed-price ceiling.
    """
    raw = (entry.metadata or {}).get("accepted_quote_price")
    if raw in (None, ""):
        return int(entry.amount)
    try:
        from decimal import Decimal

        from aitbc.utils.units import ait_to_units

        units = int(ait_to_units(Decimal(str(raw))))
    except (ArithmeticError, ValueError, TypeError):
        return int(entry.amount)
    return max(0, min(units, int(entry.amount)))


def _attestation_release_pass(
    mgr: Any, *, only_entries: list[Any] | None = None, client: Any = _ATTESTATION_CLIENT_UNSET
) -> AttestationPassResult:
    """Release LOCKED on-chain escrows that carry a sealed buyer attestation (#3085).

    Post-#3080 an escrow releases only on the buyer's ``software_job``
    record — but the ``job_tx_hash`` lived only in the provider executor's
    volatile quote map, so a pruned quote (or a ``task_attest`` that never
    arrived) left delivered work permanently unpaid while the timeout
    sweep refunded the buyer. The attestation is a chain fact: this pass
    discovers it by job id and settles the escrow coordinator-side, with
    no executor state involved. It runs *before* ``expire_stale`` in the
    same sweep so an attested escrow can never converge to a buyer refund
    (the #3049 demote path lands rows back on LOCKED and is covered here).

    Returns an :class:`AttestationPassResult`: ``attested`` maps every
    candidate with a verified sealed attestation (released or not) to its
    ``job_tx_hash``, and ``probe_failed`` lists candidates whose chain probe
    could not answer. The expire path defers both sets — an attested escrow
    is retried for release next sweep, never refunded; a probe-failed one is
    re-probed next sweep, never refunded on an unknown answer.
    """
    from aitbc.crypto.payment_escrow import EscrowStatus

    from .config import settings as _settings

    found: dict[str, str] = {}
    probe_failed: set[str] = set()
    released_task_ids: list[str] = []
    # #3456: callers inside a sweep pass pass the pass-start snapshot so the
    # whole pass uses one client; direct callers keep reading state live.
    if client is _ATTESTATION_CLIENT_UNSET:
        client = state.escrow_rpc
    if client is None or mgr is None or not _settings.task_payment_attest_release_enabled:
        return AttestationPassResult(attested=found, probe_failed=frozenset(), released=())
    if only_entries is not None:
        candidates = list(only_entries)
    else:
        now = time.time()
        locked = [e for e in mgr.get_escrows_by_status(EscrowStatus.LOCKED) if e.tx_hash_lock]
        # Expired candidates are checked uncapped — they are about to be
        # refunded, so their attestation state is the money-critical one.
        expired = [e for e in locked if e.expires_at is not None and now > float(e.expires_at)]
        expired_ids = {id(e) for e in expired}
        others = sorted(
            (e for e in locked if id(e) not in expired_ids),
            key=lambda e: e.locked_at or e.created_at or 0.0,
        )[: _settings.task_payment_attest_release_batch_size]
        candidates = expired + others
    for entry in candidates:
        _attestation_release_entry(client, mgr, entry, found, probe_failed, released_task_ids)
    return AttestationPassResult(attested=found, probe_failed=frozenset(probe_failed), released=tuple(released_task_ids))


def _record_inflight_release(mgr: Any, entry: Any, attestation: Any, inflight: Any) -> None:
    """#5104: an in-flight release is neither success nor failure.

    The chain admitted the release leg but it has not sealed yet — the
    NORMAL answer while a block is pending. It must not count in
    ``attestation_release_attempts``: five minutes of block delay is not a
    failing release, and the false UNPAID-WORK-RISK alarm lands on the one
    message that should mean unpaid work. The row stays LOCKED, the
    in-flight hash is recorded as evidence, and the next pass re-drives —
    the chain dedups to the same leg, so this posture is self-healing.
    """
    entry.metadata["attestation_job_tx_hash"] = attestation.tx_hash
    if inflight.tx_hash:
        entry.metadata["attestation_release_inflight_tx_hash"] = inflight.tx_hash
    mgr.persist_entry(entry)
    logger.info(
        "Attestation release for escrow %s (task %s) in flight — awaiting seal",
        entry.escrow_id,
        entry.task_id,
    )


def _record_attestation_release_failure(mgr: Any, entry: Any, attestation: Any, e: Exception) -> None:
    """A genuinely refused release retries next pass, never refunds — and
    repeated failures are flagged for operator review instead of silently
    stranding (#3085)."""
    entry.metadata["attestation_job_tx_hash"] = attestation.tx_hash
    entry.metadata["attestation_release_error"] = str(e)[:300]
    try:
        attempts = int(entry.metadata.get("attestation_release_attempts") or 0) + 1
    except (TypeError, ValueError):
        attempts = 1
    entry.metadata["attestation_release_attempts"] = attempts
    if attempts >= _ATTESTATION_RELEASE_FLAG_AFTER:
        # Repeated failure is not silently stranded: the verified
        # attestation keeps the escrow out of the refund path, and
        # the operator review flag makes the stuck release visible.
        entry.metadata["unpaid_work_review"] = "attested_release_failing"
        entry.metadata["unpaid_work_flagged_at"] = time.time()
        logger.error(
            "UNPAID-WORK-RISK: attested escrow %s (task %s) release has failed %d times "
            "— funds stay locked pending operator review (#3085): %s",
            entry.escrow_id,
            entry.task_id,
            attempts,
            e,
        )
    mgr.persist_entry(entry)
    logger.warning(
        "Attestation release failed for escrow %s (task %s, attempt %d): %s",
        entry.escrow_id,
        entry.task_id,
        attempts,
        e,
    )


def _attestation_release_entry(
    client: Any,
    mgr: Any,
    entry: Any,
    found: dict[str, str],
    probe_failed: set[str],
    released_task_ids: list[str],
) -> None:
    """One candidate's attestation probe + release attempt (#3085/#3382).

    Records into ``found`` (verified attestation → job_tx_hash),
    ``probe_failed`` (unknown chain answer → defer refund one pass) and
    ``released_task_ids`` (released → event-loop balancer settle, #3477).
    """
    from .services.attestation import find_sealed_attestation
    from .services.chain_escrow import EscrowReleaseInflight, make_release_submitter

    # #3382: bind the attestation to THIS escrow instance — only a record
    # sealed after this row's own lock can be its completion proof. A
    # provably dead lock skips without deferral so the expire path still
    # refunds it; pending/unknown defers like a probe failure.
    lock_pos, lock_dead = _lock_seal_position(client, entry)
    if lock_pos is None:
        if lock_dead:
            return
        probe_failed.add(entry.task_id)
        _note_attestation_probe_failure(mgr, entry)
        return
    try:
        attestation = find_sealed_attestation(
            client,
            task_id=entry.task_id,
            chain_id=entry.chain_id,
            buyer=entry.requester,
            provider=entry.agent,
            not_before=lock_pos,
        )
    # per-entry containment: a probe failure defers the refund one pass and retries next
    except Exception:  # noqa: BLE001
        probe_failed.add(entry.task_id)
        _note_attestation_probe_failure(mgr, entry)
        return
    _clear_attestation_probe_failures(mgr, entry)
    if attestation is None:
        # Probed successfully, nothing usable — a proven absence the
        # expire path may refund on.
        return
    found[entry.task_id] = attestation.tx_hash
    # #3393/#4480: the agreed price is the accepted provider quote when
    # the coordinator durably observed one; otherwise the lock amount is the
    # conservative fallback. A sealed attestation whose actual_cost falls
    # below it is the buyer's post-delivery word unilaterally cutting the
    # provider's pay, and no provider consent exists on this path (the
    # provider's signed amount_units only arrives via /complete, which
    # releases synchronously and never reaches the sweep). Auto-releasing
    # min(attested, amount) here let a token attestation settle delivered
    # work for ~nothing and refund the rest. An under-attested row stays
    # LOCKED — still in ``found``, so never refunded — and is flagged for
    # the operator settle path, which can release the agreed amount or the
    # provider can still /complete with an explicit consented amount_units.
    agreed_units = _entry_agreed_units(entry)
    if attestation.attested_units < agreed_units:
        entry.metadata["attestation_job_tx_hash"] = attestation.tx_hash
        entry.metadata["unpaid_work_review"] = "attested_below_agreed_price"
        entry.metadata["attested_units"] = str(attestation.attested_units)
        entry.metadata.setdefault("unpaid_work_flagged_at", time.time())
        mgr.persist_entry(entry)
        logger.warning(
            "UNPAID-WORK-RISK: attested escrow %s (task %s) attests %s units below "
            "the %s-unit agreed price — holding for operator/provider resolution (#3393)",
            entry.escrow_id,
            entry.task_id,
            attestation.attested_units,
            agreed_units,
        )
        return
    billed_units = min(attestation.attested_units, agreed_units)
    if billed_units <= 0:
        return
    try:
        # The whole release-attempt span stays inside per-entry
        # containment: a corrupt metadata value or a submitter-build
        # failure must not kill the sweep before expire_stale runs.
        submitter = make_release_submitter(
            client,
            entry.task_id,
            job_tx_hash=attestation.tx_hash,
            amount_units=billed_units,
            entry=entry,
        )
        released = mgr.release(entry.escrow_id, submitter=submitter)
    except EscrowReleaseInflight as inflight:
        _record_inflight_release(mgr, entry, attestation, inflight)
        return
    # per-entry containment: a failed release retries next pass, never refunds
    except Exception as e:  # noqa: BLE001
        _record_attestation_release_failure(mgr, entry, attestation, e)
        return
    entry.metadata["attestation_job_tx_hash"] = attestation.tx_hash
    entry.metadata["released_via"] = "attestation_sweep"
    entry.metadata.pop("attestation_release_error", None)
    entry.metadata.pop("attestation_release_attempts", None)
    entry.metadata.pop("attestation_release_inflight_tx_hash", None)
    mgr.persist_entry(released)
    # #3477: the balancer settle is deferred to the event loop — this
    # pass runs inside asyncio.to_thread and must not mutate
    # load-balancer state off-loop.
    released_task_ids.append(entry.task_id)
    logger.info(
        "Released escrow %s (task %s) on sealed buyer attestation %s — billed %s units",
        entry.escrow_id,
        entry.task_id,
        attestation.tx_hash,
        billed_units,
    )


def _flag_unattested_expiries(mgr: Any, expired: list[Any], attested: dict[str, str]) -> None:
    """Stamp the never-attest unpaid-work shape on refunded escrows (#3085).

    An escrow that expired with a *delivered* result (the coordinator saw
    the provider's ``task_result``) and no verified buyer attestation —
    neither a sealed on-chain record found this pass nor a
    ``attestation_job_tx_hash`` stamped by a path that verified it — is the
    residual HIGH-1 shape: work delivered, buyer refunded by timeout,
    provider unpaid by construction. (A ``task_attest`` *message* stamps
    only ``attestation_claimed_*`` keys — unverified claims never suppress
    this flag.) The refund still stands (no attestation means no proof of
    acceptance), but the row is flagged ``unpaid_work_review`` and logged
    at ERROR so the operator-review / evidence path has a durable marker
    instead of a silent refund.
    """
    for entry in expired:
        meta = entry.metadata
        has_attestation = entry.task_id in attested or bool(meta.get("attestation_job_tx_hash"))
        if has_attestation or not meta.get("result_delivered_at"):
            continue
        meta["unpaid_work_review"] = "expired_without_attestation"
        meta["unpaid_work_flagged_at"] = time.time()
        mgr.persist_entry(entry)
        logger.error(
            "UNPAID-WORK-RISK: escrow %s (task %s, agent %s) refunded at expiry although a result was "
            "delivered and the buyer never attested — operator review required (#3085)",
            entry.escrow_id,
            entry.task_id,
            entry.agent,
        )


_escrow_reconcile_cursor = 0


def _reconcile_leg_unproven(entry: Any) -> bool:
    """True while the entry's on-chain leg still needs a rejection probe (#3453).

    A leg whose tx is proven sealed carries ``metadata[<leg>_tx_confirmed]``
    equal to the tx hash — a sealed tx can never be apply-rejected, so
    re-probing it every pass is pure RPC waste. The stamp stores the hash,
    not a flag: a replacement attempt records a new hash and the probe
    resumes on its own. Rows in other statuses (PENDING/REJECTED) have no
    leg to reconcile.
    """
    from aitbc.crypto.payment_escrow import EscrowStatus

    status = getattr(entry, "status", None)
    metadata = getattr(entry, "metadata", None) or {}
    if status == EscrowStatus.LOCKED:
        tx_hash = getattr(entry, "tx_hash_lock", None)
        return bool(tx_hash) and metadata.get("lock_tx_confirmed") != str(tx_hash)
    if status == EscrowStatus.RELEASED:
        tx_hash = getattr(entry, "tx_hash_release", None)
        return bool(tx_hash) and metadata.get("release_tx_confirmed") != str(tx_hash)
    if status == EscrowStatus.REFUNDED:
        tx_hash = getattr(entry, "tx_hash_refund", None)
        return bool(tx_hash) and metadata.get("refund_tx_confirmed") != str(tx_hash)
    return False


def _reconcile_candidates(mgr: Any) -> list[Any]:
    """Probe-eligible escrows, batch-capped with rotation (#3453).

    Same shape as the terminal-settle sweeper: at most
    ``task_payment_reconcile_batch_size`` candidates per pass, resuming
    where the last pass stopped so a large unconfirmed backlog cannot
    starve the tail. Runs in the sweep's worker thread — ``settings`` is
    imported lazily like the sibling sweep functions.
    """
    global _escrow_reconcile_cursor
    from .config import settings as _settings

    eligible = [e for e in mgr.get_all_escrows() if _reconcile_leg_unproven(e)]
    batch = max(_settings.task_payment_reconcile_batch_size, 1)
    if len(eligible) <= batch:
        return eligible
    start = _escrow_reconcile_cursor % len(eligible)
    _escrow_reconcile_cursor = start + batch
    rotated = eligible[start:] + eligible[:start]
    return rotated[:batch]


@dataclass(frozen=True)
class OperatorPassResult:
    """Outcome of one operator-release pass (#5103).

    ``intent_task_ids`` — every LOCKED on-chain row carrying the operator's
    release adjudication, whatever happened to it this pass. The expire path
    defers all of them: an operator-adjudicated row never refunds.

    ``released`` lists ``task_id``s whose escrow released (or was adopted as
    released) this pass — the caller settles the balancer side on the event
    loop (#3477), exactly like the attestation pass.
    """

    intent_task_ids: frozenset = frozenset()
    released: tuple = ()


def _operator_release_pass(mgr: Any, *, client: Any) -> OperatorPassResult:
    """Finish operator-adjudicated releases before the expiry refund (#5103).

    The operator's decision is stored on the row the moment it is made; this
    pass is what executes it durably. For every LOCKED on-chain entry carrying
    ``operator_release_reason``:

    * the chain record already showing the release (the in-flight leg sealed
      while nobody retried) is ADOPTED — the row converges to RELEASED with
      the chain's own hash and no new send;
    * otherwise the release is re-driven through the manager with the same
      binding as the original call (attestation hash and amount the operator
      adjudicated, stored with the decision) — the chain dedups a live
      in-flight leg, a dropped one is re-admitted fresh;
    * a probe or send that cannot answer defers the row to the next pass.

    Whatever the outcome, every intent-carrying task id is reported so the
    expire path can never refund an operator-adjudicated row.
    """
    from aitbc.crypto.payment_escrow import EscrowStatus

    released: list[str] = []
    if client is None or mgr is None:
        # No chain client: nothing can be probed or re-driven, but the intent
        # set still reports so the rows defer rather than refund (#3456 shape).
        intent = (
            frozenset(
                e.task_id
                for e in mgr.get_escrows_by_status(EscrowStatus.LOCKED)
                if getattr(e, "tx_hash_lock", None) and e.metadata.get("operator_release_reason")
            )
            if mgr is not None
            else frozenset()
        )
        return OperatorPassResult(intent_task_ids=intent, released=())
    locked = [
        e
        for e in mgr.get_escrows_by_status(EscrowStatus.LOCKED)
        if getattr(e, "tx_hash_lock", None) and e.metadata.get("operator_release_reason")
    ]
    intent_ids = frozenset(e.task_id for e in locked)
    for entry in locked:
        if entry.metadata.get("operator_refund_reason"):
            # #5225: corruption shape — both directions present. Neither fires;
            # the refund pass logs the critical. Never release against a
            # possibly-newer refund adjudication.
            import logging

            logging.getLogger(__name__).critical(
                "ALERT: escrow %s (task %s) carries BOTH operator release and refund intents — "
                "contradictory adjudications; nothing fires until a human reconciles the row",
                entry.escrow_id,
                entry.task_id,
            )
            continue
        _operator_release_entry(client, mgr, entry, released)
    return OperatorPassResult(intent_task_ids=intent_ids, released=tuple(released))


def _operator_release_entry(client: Any, mgr: Any, entry: Any, released: list[str]) -> None:
    """One adjudicated row's adopt-or-redrive, all inside per-entry containment."""
    import logging

    from .services.chain_escrow import make_release_submitter, record_matches_entry

    log = logging.getLogger(__name__)
    try:
        try:
            record = client.get_escrow_record(entry.task_id)
        # Probe failure defers the row, never refunds it.
        except Exception as e:  # noqa: BLE001
            log.warning(
                "Operator-release record probe failed for escrow %s (task %s) — deferring: %s",
                entry.escrow_id,
                entry.task_id,
                e,
            )
            return
        if isinstance(record, dict) and record.get("released_at") and record_matches_entry(record, entry):
            # Adoption: the chain shows the release sealed — the in-flight leg
            # landed while nobody retried. The row converges through the
            # manager's ordinary release path with the chain-proven hash; no
            # new transaction is sent.
            chain_hash = str(record.get("release_tx_hash") or entry.metadata.get("release_inflight_tx_hash") or "")
            if not chain_hash:
                log.warning(
                    "Operator-release adoption for escrow %s has no chain hash — deferring",
                    entry.escrow_id,
                )
                return
            try:
                mgr.release(entry.escrow_id, submitter=lambda *_a: chain_hash)
                released.append(entry.task_id)
                log.warning(
                    "Operator release for escrow %s (task %s) adopted from chain truth: %s",
                    entry.escrow_id,
                    entry.task_id,
                    chain_hash,
                )
            # Per-entry containment — the adoption retries next pass.
            except Exception as e:  # noqa: BLE001
                log.warning("Operator-release adoption failed for escrow %s: %s", entry.escrow_id, e)
            return
        # Re-drive: the chain shows no release — either the leg is live
        # (dedups), dropped (re-admitted fresh), or never really sent.
        amount_units = entry.metadata.get("operator_release_amount_units")
        submitter = make_release_submitter(
            client,
            entry.task_id,
            job_tx_hash=entry.metadata.get("attestation_job_tx_hash"),
            amount_units=int(amount_units) if amount_units is not None else None,
            entry=entry,
        )
        try:
            mgr.release(entry.escrow_id, submitter=submitter)
            released.append(entry.task_id)
        # In-flight and send failures alike retry next pass.
        except Exception as e:  # noqa: BLE001
            from .services.chain_escrow import EscrowReleaseInflight

            if isinstance(e, EscrowReleaseInflight):
                # Re-stamp the live leg exactly like the synchronous path (#4506).
                tx_hash = getattr(e, "tx_hash", None)
                if tx_hash:
                    entry.metadata["release_inflight_tx_hash"] = str(tx_hash)
                    try:
                        mgr.persist_entry(entry)
                    except Exception:  # noqa: BLE001
                        log.exception("inflight re-stamp bookkeeping failed for %s", entry.escrow_id)
            else:
                log.warning("Operator release re-drive failed for escrow %s (task %s): %s", entry.escrow_id, entry.task_id, e)
    # One row's failure must never kill the pass.
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("operator-release pass entry failure for %s", getattr(entry, "escrow_id", "?"))


def _operator_refund_pass(mgr: Any, *, client: Any) -> frozenset[str]:
    """Finish operator-adjudicated refunds (#5225) — the exact mirror of the
    release pass. For every LOCKED on-chain entry carrying
    ``operator_refund_reason``:

    * the chain record already showing the refund (the failed send actually
      landed and sealed while the service was down) is ADOPTED — the row
      converges to REFUNDED with the chain's own hash and no new send;
    * otherwise the refund is re-driven through the manager with the same
      binding as the original call;
    * a probe or send that cannot answer defers the row to the next pass;
    * a row carrying BOTH intents is corruption, never an adjudication —
      neither direction fires; it waits for a human.

    Returns the task ids of every refund-intent row so the expiry path can
    leave them to this pass — including the contradiction rows, which the
    expiry refund must never sweep either.
    """
    from aitbc.crypto.payment_escrow import EscrowStatus

    if mgr is None:
        return frozenset()
    rows = [
        e
        for e in mgr.get_escrows_by_status(EscrowStatus.LOCKED)
        if getattr(e, "tx_hash_lock", None) and e.metadata.get("operator_refund_reason")
    ]
    intent_ids = frozenset(e.task_id for e in rows)
    if client is None:
        # No chain client: defer — the rows report through the intent set so
        # the expiry path never blind-refunds a contradictory one either.
        return intent_ids
    for entry in rows:
        _operator_refund_entry(client, mgr, entry)
    return intent_ids


def _operator_refund_entry(client: Any, mgr: Any, entry: Any) -> None:
    """One adjudicated refund row's adopt-or-redrive, per-entry containment."""
    import logging

    from .services.chain_escrow import make_refund_submitter, record_matches_entry

    log = logging.getLogger(__name__)
    try:
        if entry.metadata.get("operator_release_reason"):
            # Corruption, never an adjudication: post-#5225 the newest write
            # clears the older direction atomically, so both-present means the
            # store itself is untrustworthy for this row. Neither side fires.
            log.critical(
                "ALERT: escrow %s (task %s) carries BOTH operator release and refund intents — "
                "contradictory adjudications; nothing fires until a human reconciles the row",
                entry.escrow_id,
                entry.task_id,
            )
            return
        try:
            record = client.get_escrow_record(entry.task_id)
        # Probe failure defers the row, never sends blind.
        except Exception as e:  # noqa: BLE001
            log.warning(
                "Operator-refund record probe failed for escrow %s (task %s) — deferring: %s",
                entry.escrow_id,
                entry.task_id,
                e,
            )
            return
        refunded_on_chain = isinstance(record, dict) and (record.get("refunded_at") or record.get("state") == "refunded")
        if refunded_on_chain and record_matches_entry(record, entry):
            # Adoption: the failed send actually landed and sealed while the
            # service was down — converge through the manager's ordinary refund
            # path with the chain-proven hash; no new transaction is sent.
            chain_hash = str(record.get("refund_tx_hash") or "")
            if not chain_hash:
                log.warning(
                    "Operator-refund adoption for escrow %s has no chain hash — deferring",
                    entry.escrow_id,
                )
                return
            try:
                mgr.refund(entry.escrow_id, submitter=lambda *_a: chain_hash)
                log.warning(
                    "Operator refund for escrow %s (task %s) adopted from chain truth: %s",
                    entry.escrow_id,
                    entry.task_id,
                    chain_hash,
                )
            # Per-entry containment — the adoption retries next pass.
            except Exception as e:  # noqa: BLE001
                log.warning("Operator-refund adoption failed for escrow %s: %s", entry.escrow_id, e)
            return
        # Re-drive: the chain shows no refund — the failed send never landed
        # (or landed and died); the chain dedups a live in-flight leg.
        submitter = make_refund_submitter(client, entry.task_id, reason="operator_refund", entry=entry)
        try:
            mgr.refund(entry.escrow_id, submitter=submitter)
        # Send failures retry next pass.
        except Exception as e:  # noqa: BLE001
            log.warning("Operator refund re-drive failed for escrow %s (task %s): %s", entry.escrow_id, entry.task_id, e)
    # One row's failure must never kill the pass.
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("operator-refund pass entry failure for %s", getattr(entry, "escrow_id", "?"))


@_sweep_thread
def _escrow_sweep_pass(mgr: Any) -> tuple[list[Any], tuple[str, ...]]:
    """One expire/refund pass, preceded by the #2744 lock reconcile.

    Runs in a worker thread (#1750): the reconcile probe and refund submitters
    are synchronous httpx and must stay off the event loop. Returns
    ``(expired entries, attestation-released task_ids)`` — the caller
    settles the balancer side on the event loop (#3477).

    #3456: the chain client is captured ONCE per pass. Shutdown clears
    ``state.escrow_rpc`` while this thread may still be running; every chain
    touch below uses the snapshot, and when the snapshot is ``None`` every
    on-chain (``tx_hash_lock``) row is deferred — a local-only "refund"
    would record REFUNDED with no chain tx while the lock stays live.
    """
    from aitbc.crypto.payment_escrow import EscrowStatus

    from .services.chain_escrow import (
        reconcile_rejected_lock,
        reconcile_rejected_refund,
        reconcile_rejected_release,
    )

    rpc = state.escrow_rpc
    if rpc is not None:
        for esc in _reconcile_candidates(mgr):
            # #2926: settle txs admitted to the mempool can still be
            # apply-rejected — a falsely-RELEASED/REFUNDED row strands the
            # escrowed funds outside every worklist. Settle reconciles run
            # first: a reverted row lands back on LOCKED, where the lock
            # reconcile below can resolve a dead lock in the same pass.
            # #3390: every verdict — flip or #3453 probe stamp — applies
            # through the manager's attempt-scoped CAS, which persists
            # atomically; a settle cycle landing mid-probe wins the CAS.
            for reconcile, reason_key in (
                (reconcile_rejected_release, "release_rejected_reason"),
                (reconcile_rejected_refund, "refund_rejected_reason"),
            ):
                if reconcile(rpc, esc, mgr):
                    logger.warning(
                        "Escrow %s %s rejected on-chain for task %s: %s",
                        esc.escrow_id,
                        reason_key.removesuffix("_rejected_reason"),
                        esc.task_id,
                        esc.metadata.get(reason_key),
                    )
            if reconcile_rejected_lock(rpc, esc, mgr):
                logger.warning(
                    "Escrow %s lock rejected on-chain for task %s: %s",
                    esc.escrow_id,
                    esc.task_id,
                    esc.metadata.get("lock_rejected_reason"),
                )
    # #3085: settle attested escrows BEFORE the expire refund — a sealed
    # buyer attestation is proof of acceptance and must release, never
    # refund. This also covers rows the terminal-settle sweeper demoted
    # back to LOCKED (#3049 convergence). ``skip_task_ids`` keeps every
    # attested (release retried next sweep) and probe-unknown (re-probed
    # next sweep) expired entry out of the refund path in this pass.
    pass_result = _attestation_release_pass(mgr, client=rpc)
    skip_task_ids = set(pass_result.attested) | set(pass_result.probe_failed)
    # #5103: operator-adjudicated rows run the same never-refunded gauntlet —
    # the pass finishes or adopts the adjudicated release first, and every
    # intent-carrying task id stays out of the refund path regardless.
    op_result = _operator_release_pass(mgr, client=rpc)
    skip_task_ids |= set(op_result.intent_task_ids)
    # #5225: operator-adjudicated refunds finish here too — the pass owns
    # these rows (expiry must not double-drive them, and a contradiction row
    # must never be swept by anyone).
    refund_intent = _operator_refund_pass(mgr, client=rpc)
    skip_task_ids |= set(refund_intent)
    if rpc is None:
        # #3456: no chain client this pass — defer every on-chain row so
        # expire_stale can only take the local refund path for bookkeeping
        # entries. They stay LOCKED and are retried by a later pass/restart.
        deferred = {e.task_id for e in mgr.get_escrows_by_status(EscrowStatus.LOCKED) if getattr(e, "tx_hash_lock", None)}
        if deferred:
            logger.warning(
                "Escrow RPC client unavailable — deferring %d on-chain escrow refund(s) this pass (#3456)",
                len(deferred),
            )
        skip_task_ids |= deferred
    expired: list[Any] = mgr.expire_stale(
        refund_submitter_for=_refund_submitter_factory(rpc),
        skip_task_ids=skip_task_ids,
    )
    _flag_unattested_expiries(mgr, expired, pass_result.attested)
    return expired, tuple(pass_result.released) + tuple(op_result.released)


def _escrow_sweep_once(mgr: Any) -> list[Any]:
    """Expired entries only — compat wrapper for ``_escrow_sweep_pass``."""
    expired, _released_task_ids = _escrow_sweep_pass(mgr)
    return expired


async def sweep_stale_escrows() -> None:
    """Background task: expire/refund escrows past their timeout (v0.25).

    Sleeps ``settings.task_payment_sweep_seconds`` between passes; 0 disables.
    """
    from .config import settings as _settings
    from .routers.tasks import _settle_load_balancer_assignment

    while True:
        try:
            if state.payment_escrow:
                expired, released_task_ids = await asyncio.to_thread(_escrow_sweep_pass, state.payment_escrow)
                # #3477: balancer settles happen here on the event loop —
                # the pass itself ran in a worker thread. Both the
                # attestation releases and the expiry fails go through the
                # #1749 pending guard so nothing double-counts.
                for task_id in released_task_ids:
                    _settle_load_balancer_assignment(task_id, success=True)
                if expired:
                    logger.info("Expired %d stale escrow(s): %s", len(expired), [e.escrow_id for e in expired])
                    for entry in expired:
                        _settle_load_balancer_assignment(entry.task_id, success=False, error_message="escrow_expired")
        except _ops_error_types() as e:
            logger.error("Error sweeping stale escrows: %s", e)
        await asyncio.sleep(max(_settings.task_payment_sweep_seconds, 5.0))


@_sweep_thread
def _orphan_sweep_once() -> dict[str, int]:
    """One orphaned-escrow reconcile pass (#2998), run in a worker thread.

    The chain point-reads and refund submits are synchronous httpx — same
    off-loop rule as ``_escrow_sweep_once`` (#1750).
    """
    from .config import settings as _settings
    from .services.orphan_escrow_sweeper import OrphanedTaskEscrowSweeper

    sweeper = OrphanedTaskEscrowSweeper(
        payment_escrow=state.payment_escrow,
        escrow_rpc=state.escrow_rpc,
        load_balancer=state.load_balancer,
        grace_seconds=_settings.task_payment_orphan_grace_seconds,
        batch_size=_settings.task_payment_orphan_sweep_batch_size,
        dry_run=_settings.task_payment_orphan_sweep_dry_run,
    )
    return sweeper.run_once()


async def sweep_orphaned_task_escrows() -> None:
    """Background task: reconcile escrows whose chain lock outlived the local row (#2998).

    Sleeps ``settings.task_payment_orphan_sweep_seconds`` between passes;
    0 disables. Registered only when task-payment escrow is enabled.
    """
    from .config import settings as _settings

    while True:
        try:
            counts = await asyncio.to_thread(_orphan_sweep_once)
            if counts["candidates"]:
                logger.info(
                    "Orphaned escrow sweep: candidates=%s adopted=%s refunded=%s failed=%s deferred=%s skipped=%s",
                    counts["candidates"],
                    counts["adopted"],
                    counts["refunded"],
                    counts["failed"],
                    counts["deferred"],
                    counts["skipped"],
                )
        except _ops_error_types() as e:
            logger.error("Error sweeping orphaned escrows: %s", e)
        await asyncio.sleep(max(_settings.task_payment_orphan_sweep_seconds, 5.0))


@_sweep_thread
def _terminal_sweep_once() -> dict[str, int]:
    """One terminal-settle reconcile pass (#3026), run in a worker thread.

    The chain probes are synchronous httpx — same off-loop rule as
    ``_escrow_sweep_once`` (#1750).
    """
    from .config import settings as _settings
    from .services.terminal_settle_sweeper import TerminalSettleSweeper

    sweeper = TerminalSettleSweeper(
        payment_escrow=state.payment_escrow,
        escrow_rpc=state.escrow_rpc,
        grace_seconds=_settings.task_payment_terminal_grace_seconds,
        batch_size=_settings.task_payment_terminal_sweep_batch_size,
        dry_run=_settings.task_payment_terminal_sweep_dry_run,
    )
    return sweeper.run_once()


async def sweep_terminal_settles() -> None:
    """Background task: demote terminal escrows whose settle tx never sealed (#3026).

    Sleeps ``settings.task_payment_terminal_sweep_seconds`` between passes;
    0 disables. Registered only when task-payment escrow is enabled.
    """
    from .config import settings as _settings

    while True:
        try:
            counts = await asyncio.to_thread(_terminal_sweep_once)
            if counts["candidates"]:
                logger.info(
                    "Terminal settle sweep: candidates=%s confirmed=%s demoted=%s failed=%s skipped=%s",
                    counts["candidates"],
                    counts["confirmed"],
                    counts["demoted"],
                    counts["failed"],
                    counts["skipped"],
                )
        except _ops_error_types() as e:
            logger.error("Error sweeping terminal escrows: %s", e)
        await asyncio.sleep(max(_settings.task_payment_terminal_sweep_seconds, 5.0))


async def purge_expired_fallback_messages() -> None:
    """Background task: hourly retention purge for the SQLite message fallback (#3832).

    ``MessageStorage`` purges expired rows on the store path, so while Redis
    is down *and* traffic is idle nothing ever deleted them — the table grew
    (or kept dead rows) forever. This loop runs the same TTL DELETE on a
    timer, mirroring ``expire_old_requests``' hourly cadence. No-op when no
    SQLite fallback is configured; the first pass runs at startup.
    """
    while True:
        try:
            if state.message_storage is not None:
                await state.message_storage.purge_expired_messages()
        except _ops_error_types() as e:
            logger.error("Error purging expired fallback messages: %s", e)
        await asyncio.sleep(3600)


async def sweep_stale_assignments() -> None:
    """Background task: fail load-balancer assignments that never reported (#1749).

    Without a reaper, ``pending_tasks`` stayed elevated forever once an agent
    stopped reporting — eventually every ``POST /tasks/submit`` failed with
    'no suitable agent found'.
    """
    while True:
        try:
            if state.load_balancer is not None:
                # #3467: the scan mutates balancer state so it stays on the
                # event loop (#3477); only the per-assignment SQLite writes
                # move off-loop.
                expired, pending = state.load_balancer.expire_stale_assignments_deferred()
                if expired:
                    logger.info("Timed out %d stale task assignment(s): %s", len(expired), expired)
                if pending:
                    await asyncio.to_thread(state.load_balancer.persist_assignments, pending)
        except _ops_error_types() as e:
            logger.error("Error sweeping stale task assignments: %s", e)
        await asyncio.sleep(60)


async def _start_workflow_orchestrator(redis_url: str) -> None:
    """#2014: construct the shared orchestrator singleton with the service
    Redis URL and start() it so workflow definitions/executions persist.
    Extracted so the lifespan wiring itself is pinned by test."""
    from .workflow import get_orchestrator

    state.workflow_orchestrator = get_orchestrator(redis_url=redis_url)
    await state.workflow_orchestrator.start()


def _collect_alert_metrics() -> dict[str, Any]:
    """Real metrics for one alert-evaluation cycle (#3459).

    Sourced from the same performance summary ``/system/health`` reports
    plus live registry/process readings — the values the default rules and
    SLA feeds are scaled for (error_rate fraction, seconds, 0-100 percents).
    """
    import psutil

    from .monitoring.prometheus_metrics import performance_monitor

    performance = performance_monitor.get_performance_summary()
    registry = state.agent_registry
    agents = getattr(registry, "agents", None) or {}
    return {
        "error_rate": float(performance.get("error_rate", 0.0)),
        "avg_response_time": float(performance.get("avg_response_time", 0.0)),
        "active_agents": len(agents),
        "memory_usage_percent": float(psutil.virtual_memory().percent),
        "cpu_usage_percent": float(psutil.cpu_percent()),
    }


def _evaluate_alert_cycle(alert_manager: Any) -> None:
    try:
        # Cheap synchronous pass — rule eval is dict work; triggered
        # notifications are scheduled via create_task_with_logging.
        alert_manager.evaluate_cycle(_collect_alert_metrics())
    except _ops_error_types() as e:
        logger.error("Error evaluating alert rules: %s", e)


async def evaluate_alert_rules() -> None:
    """Background task: feed real metrics into the alert/SLA engine (#3459).

    ``evaluate_rules`` had no caller, so ``/v1/alerts`` was structurally
    empty and ``/system/health`` always reported healthy. Sleeps
    ``settings.agent_alert_eval_seconds`` between cycles; 0 disables.
    """
    from .config import settings as _settings
    from .monitoring.alerting import alert_manager

    while True:
        interval = max(_settings.agent_alert_eval_seconds, 5.0)
        if _settings.agent_alert_eval_seconds > 0:
            _evaluate_alert_cycle(alert_manager)
        await asyncio.sleep(interval)


def _wire_distributor_escrow_tombstones() -> None:
    """#3027: escrow init runs after the distributor is built — wire it now so
    each created assignment tombstones the task's escrow rows. The orphan
    sweeper's distributed-check must survive the balancer evicting the
    assignment record; without this the tombstone only lands on the
    sweeper's first observation, leaving an eviction-before-probe gap.
    """
    if state.task_distributor is not None:
        state.task_distributor.payment_escrow = state.payment_escrow


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("Starting AITBC Agent Coordinator...")
    from .protocols.communication import CommunicationManager
    from .routing.agent_discovery import AgentRegistry
    from .routing.load_balancer import LoadBalancer, LoadBalancingStrategy, TaskDistributor
    from .storage.assignment_store import TaskAssignmentStore
    from .storage.message_storage import MessageStorage, PeerStorage

    from .config import settings

    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/1")
    database_url = settings.database_url
    logger.info("Using Redis URL: %s", _sanitize_url(redis_url))
    state.agent_registry = AgentRegistry(redis_url=redis_url)
    await state.agent_registry.start()
    # #3488: AgentDiscoveryService deleted — its handlers were never wired,
    # and handle_discovery_request was an unsigned registration path if they
    # ever had been.
    # #2163: assignments persist to the shared agent DB (same write-through
    # convention as the escrow store) so a restart cannot strand escrowed
    # tasks whose task -> agent mapping lived only in memory.
    state.load_balancer = LoadBalancer(state.agent_registry, assignment_store=TaskAssignmentStore())
    state.load_balancer.set_strategy(LoadBalancingStrategy.LEAST_CONNECTIONS)
    state.task_distributor = TaskDistributor(state.load_balancer)
    state.communication_manager = CommunicationManager("agent-coordinator")
    from .protocols.communication import BroadcastProtocol

    state.communication_manager.add_protocol("broadcast", BroadcastProtocol("agent-coordinator"))
    state.message_storage = MessageStorage(redis_url=redis_url, database_url=database_url)
    state.peer_storage = PeerStorage(redis_url=redis_url)
    await state.message_storage.start()
    await state.peer_storage.start()

    # #2014: start the workflow orchestrator. The routers resolve the same
    # get_orchestrator() singleton; without start() its redis client stayed
    # None, so create_workflow returned 200 but persisted nothing — list
    # read empty and execute 404'd (S10 paid-leg blocker).
    await _start_workflow_orchestrator(redis_url)

    # Wire the WebSocket connection manager to the persisted message storage
    # so it can restore topic subscriptions on agent reconnect.
    from .websocket import get_connection_manager

    connection_manager = get_connection_manager()
    connection_manager.message_storage = state.message_storage

    _task_registry.create_task(state.task_distributor.start_distribution, name="task_distribution")

    # #3832: periodic TTL purge for the SQLite message fallback — the
    # store-path purge alone leaves expired rows while Redis is down and
    # no new messages arrive.
    _task_registry.create_task(purge_expired_fallback_messages, name="message_fallback_purge")

    # v0.6.5: Initialize payment escrow (feature-flagged via settings)
    if settings.task_payment_escrow_enabled:
        from aitbc.crypto import PaymentEscrow

        from .services.chain_escrow import ChainEscrowClient
        from .storage.escrow_store import TaskEscrowStore

        # Durable bookkeeping: escrows persist to the shared agent DB so a
        # restart reloads LOCKED entries instead of stranding on-chain funds.
        state.payment_escrow = PaymentEscrow(
            default_timeout=settings.task_payment_timeout_seconds,
            store=TaskEscrowStore(),
        )
        # v0.25: on-chain escrow via the same /rpc/escrow/* routes the
        # market uses. The callbacks are built per call in the tasks
        # router (the four-arg EscrowCallback signature can't carry the
        # task_id/lock_tx context the chain endpoints need).
        state.escrow_rpc = ChainEscrowClient(
            settings.blockchain_rpc_url,
            api_key=settings.blockchain_rpc_api_key or None,
            settlement_api_key=settings.blockchain_rpc_settlement_api_key or None,
        )
        logger.info(
            "Payment escrow enabled (timeout=%ss, chain_rpc=%s)",
            settings.task_payment_timeout_seconds,
            _sanitize_url(settings.blockchain_rpc_url),
        )
        if settings.task_payment_sweep_seconds > 0:
            _task_registry.create_task(sweep_stale_escrows, name="escrow_expiry_sweeper")
        # #2998: reconcile escrows whose chain lock outlived a PENDING/REJECTED
        # local row — the expire sweep only sees LOCKED entries.
        if settings.task_payment_orphan_sweep_enabled and settings.task_payment_orphan_sweep_seconds > 0:
            _task_registry.create_task(sweep_orphaned_task_escrows, name="orphaned_escrow_sweeper")
        # #3026: RELEASED/REFUNDED rows are recorded at mempool admission — a
        # settle tx evicted before sealing must be demoted back to LOCKED or
        # the escrowed funds strand outside every worklist.
        if settings.task_payment_terminal_sweep_enabled and settings.task_payment_terminal_sweep_seconds > 0:
            _task_registry.create_task(sweep_terminal_settles, name="terminal_settle_sweeper")
    else:
        logger.info("Payment escrow disabled (task_payment_escrow_enabled=False)")

    _wire_distributor_escrow_tombstones()

    # #1749: assignment reaper runs regardless of escrow config — unpaid
    # tasks have no escrow sweeper to fail them.
    _task_registry.create_task(sweep_stale_assignments, name="stale_assignment_sweeper")

    # #3459: the alerting/SLA engine is only live if something feeds it —
    # evaluate_cycle had no caller, leaving /v1/alerts empty and
    # /system/health permanently "healthy". The task self-gates on
    # agent_alert_eval_seconds so lifespan stays under the c901 cap.
    _task_registry.create_task(evaluate_alert_rules, name="alert_rule_evaluator")

    # #3463: hydrate consensus persistence here — the module singleton is
    # built at import time and must not touch the DB there; a boot-time DB
    # outage retries lazily on first consensus call instead of dropping
    # the store for the process lifetime.
    from .consensus.distributed_consensus import distributed_consensus

    distributed_consensus.ensure_hydrated()

    # Initialize coin requests DB and start background expiration task (v0.5.9 §3)
    init_db()
    _task_registry.create_task(expire_old_requests, name="expire_old_requests")
    logger.info("Coin requests DB initialized, expiration task started")

    logger.info("Agent Coordinator started successfully")
    yield
    logger.info("Shutting down AITBC Agent Coordinator...")
    await _task_registry.cancel_all(timeout=5.0)
    # create_task_with_logging spawns (heartbeat monitor, cleanup loops,
    # per-alert notifications, workflow runners) register with the shared
    # global registry — cancel them too so they cannot outlive shutdown
    # or keep writing to closed stores (#1602).
    from aitbc.async_tasks import get_global_registry

    await get_global_registry().cancel_all(timeout=5.0)
    if state.agent_registry:
        await state.agent_registry.stop()
    if state.message_storage:
        await state.message_storage.stop()
    if state.peer_storage:
        await state.peer_storage.stop()
    # #3905: stop accepting new blocking-pool work before the chain client
    # closes — queued calls cancel, running threads finish in background.
    shutdown_io_executor()
    # #3456: sweep worker threads survive task cancellation — join them
    # (bounded) before closing the chain client so no in-flight pass can
    # submit a refund against a closed client or record REFUNDED with no tx.
    _join_sweep_threads()
    if state.escrow_rpc:
        # ChainEscrowClient.close() is synchronous
        state.escrow_rpc.close()  # ratchet: unawaited-async
        state.escrow_rpc = None
    if state.workflow_orchestrator:
        await state.workflow_orchestrator.stop()
        state.workflow_orchestrator = None
    logger.info("Agent Coordinator shut down")
