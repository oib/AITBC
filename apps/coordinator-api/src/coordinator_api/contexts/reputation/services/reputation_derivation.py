"""Measurable provider subscores derived from ground-truth rows (#3135, REP-DERIVE-1).

The legacy ``AgentReputation``/``trust_score`` composite mixes self-reported and
star-style inputs. This module is the first slice of the replacement: five
subscores computed *only* from recorded ground truth — ``Job`` rows,
``JobPayment`` rows, ``Miner`` heartbeats and ``GPURegistry`` listings — each
reported with its sample size and an ``ok``/``insufficient_data`` status.

Subscores (all 0–100 unless noted):

- ``success_rate`` — ``COMPLETED / (COMPLETED+FAILED+EXPIRED)`` over the
  provider's terminal ``Job`` rows. ``QUEUED``/``RUNNING`` are not outcomes and
  ``CANCELED`` is a client-initiated abort, so neither counts for or against
  the provider.
- ``settlement_rate`` — ``released / terminal`` over the provider's
  ``JobPayment`` rows joined via ``Job.payment_id``. Terminal payment states
  are ``released``/``refunded``/``settlement_failed``; ``pending``,
  ``escrowed``, ``confirmed``, ``pending_acceptance`` and ``disputed`` are
  still in flight and pre-escrow failures (``failed``/``skipped``) never moved
  funds, so all of those are excluded from *both* sides. Jobs with no
  ``payment_id`` and payments not yet terminal are excluded the same way.
- ``exec_time`` — mean wall-clock ``completed_at - started_at`` over
  ``COMPLETED`` jobs carrying both timestamps, excluding ``gpu_compute``
  payloads: a rental's wall-clock *is* the purchased window, not a speed
  signal. No per-job ETA/quoted duration exists for inference-class jobs
  (``Job.duration_seconds``/payload durations only appear on rentals), so the
  average is normalized against fixed documented bands rather than a quote.
- ``uptime`` — measured availability when history exists, point-in-time
  otherwise (REP-UPTIME-1). ``MinerUptimeSampler`` records one
  ``MinerUptimeSample`` row per miner per sample bucket
  (``COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS``, default 60 s); a miner
  with ≥ ``_UPTIME_MIN_WINDOW_SAMPLES`` samples inside the trailing
  ``_UPTIME_WINDOW_SECONDS`` (24 h) scores ``100 × online_samples /
  total_samples``. Miners below that gate — and deployments where the
  sampler has not run — keep the point-in-time approximation:
  ``Miner.status`` plus ``last_heartbeat`` freshness on the dispatch
  "online" bar (``status == ONLINE`` and heartbeat fresher than
  ``COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS``, default 300 s).
  Best-of across resolved miners either way; ``detail.point_in_time`` is
  true only when *no* resolved miner had enough samples.
- ``verified_hw`` — evidence-existence signal, *not* hardware attestation:
  ``GPURegistry`` rows linked to the provider's miner ids. A listing bound to
  an on-chain energy ``resource_id`` scores 100; an unbound (self-declared
  specs) listing scores 60. No listings → ``insufficient_data``: absence of a
  registry row is not evidence of absent hardware (inference-only providers
  never list GPUs).

``MIN_SAMPLES`` (10, per the #3135 design comment) gates the three
event-derived subscores — ``success_rate``, ``settlement_rate`` and
``exec_time`` — whose ``samples`` are statistical counts. ``uptime`` has its
own per-miner history gate (``_UPTIME_MIN_WINDOW_SAMPLES`` samples in the
trailing window before the measured fraction is trusted) and ``verified_hw``
is a single-observation signal: both answer ``ok`` whenever their evidence
exists, because a count threshold cannot make a heartbeat snapshot, a
listing, or a too-short sample window more truthful.

Provider key resolution accepts either a wallet address (``Job.provider_address``
/ ``Miner.capabilities.wallet_address``) or a miner/agent id
(``Job.assigned_miner_id`` / ``Miner.id``). The G2 provider binding makes the
two identities one entity, so resolution expands along it: a wallet key pulls
in every miner declaring that payout wallet, a miner key pulls in its wallet,
and the job set is the union of ``assigned_miner_id`` matches and
``provider_address`` matches (case-insensitive on the 0x form). The raw key
always participates, so historical rows referencing unregistered ids still
count. Collision risk: a string that is simultaneously a miner id and a wallet
address would merge two providers' histories — practically impossible since
miner ids are not 0x addresses, but the OR semantics are documented rather
than silently assumed away. ``provider_address`` on unpriced jobs is
client-supplied metadata (the G1/G2 binding only constrains offer-priced,
escrowed work), so attribution there is best-effort.

``performance_score`` is a weighted mean of the ``ok`` subscores only
(``success_rate`` .40, ``settlement_rate`` .25, ``exec_time`` .20,
``uptime`` .10, ``verified_hw`` .05, weights renormalized over available
subscores), ``None`` when nothing is measurable. It is deliberately separate
from the legacy ``trust_score`` composite — this layer measures, it does not
fold into the old score.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import desc, or_
from sqlalchemy.orm import defer
from sqlmodel import Session, col, select

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc_shared import JobPayment

from ...infrastructure.domain.job import Job
from ...infrastructure.domain.miner import Miner
from ...infrastructure.domain.miner_uptime_sample import MinerUptimeSample
from ...infrastructure.services.jobs import _MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS
from ...market.domain.gpu_market import GPURegistry
from ...payments.provider_binding import (
    looks_like_wallet_address,
    miner_wallet_address,
    same_address,
)

logger = get_logger(__name__)

# Minimum observations before an event-derived subscore is allowed to claim a
# score at all (#3135 design comment: "minimum sample size before subscores
# display (suggest n>=10 else insufficient_data)").
MIN_SAMPLES = 10

# ``_provider_jobs`` feeds every job-derived subscore; loading a provider's
# entire job history per call grew without bound (#3840 MEM-COORD-SQL-ALL-1).
# Reputation is a recent-history signal, so the subscores evaluate the most
# recent ``_MAX_PROVIDER_JOBS`` jobs instead.
_MAX_PROVIDER_JOBS = 10_000


class _SubscoreJobRow(Protocol):
    """The Job attributes the subscore formulas read — nothing else.

    ``Job`` satisfies this structurally; :class:`_ProviderJobRow` is the
    scalar projection ``_provider_jobs`` actually queries (#3864).
    """

    state: str
    payment_id: str | None
    started_at: datetime | None
    completed_at: datetime | None
    payload: dict[str, Any]


@dataclass
class _ProviderJobRow:
    """Scalar projection of one provider job for the subscore formulas.

    #3864 MEM-JOB-BLOB-MATERIALIZE-1: ``Job`` carries megabyte-class JSON
    columns (``payload``/``result``/``receipt``/``constraints``/
    ``energy_quote_snapshot`` — caller-controlled up to the 10 MiB body
    cap). Derivation reads only ``state``/``payment_id``/the two exec
    timestamps, plus ``payload["type"]`` to exclude ``gpu_compute`` rentals
    from ``exec_time`` — so the query extracts that single key in SQL
    instead of materializing the documents.
    """

    state: str
    payment_id: str | None
    started_at: datetime | None
    completed_at: datetime | None
    payload: dict[str, Any] = field(default_factory=dict)


# Job.state values that represent an outcome the provider can be judged on.
# JobState also has QUEUED/RUNNING (not outcomes) and CANCELED (client abort —
# not provider fault), none of which belong in either side of the ratio.
_JOB_STATE_COMPLETED = "COMPLETED"
_TERMINAL_JOB_STATES = frozenset({_JOB_STATE_COMPLETED, "FAILED", "EXPIRED"})

# JobPayment.status outcomes *after* escrow exists. pending/escrowed/confirmed/
# pending_acceptance/disputed are still in flight; failed/skipped never moved
# funds (pre-escrow), so neither side counts them.
_SETTLEMENT_TERMINAL_STATES = frozenset({"released", "refunded", "settlement_failed"})
_SETTLEMENT_RELEASED = "released"

# gpu_compute payloads are fixed-window rentals: completed_at - started_at is
# the purchased duration plus slack, not execution latency.
_RENTAL_JOB_TYPE = "gpu_compute"

# exec_time bands: (max avg seconds, score). Anchored to real system bounds —
# the default job TTL is 900 s and gpu_compute rentals cap at 3600 s — because
# no per-job ETA exists to normalize against. Above the last band the score
# floors at _EXEC_TIME_FLOOR_SCORE rather than zero: measured-but-slow is not
# measured-and-broken.
_EXEC_TIME_BANDS: tuple[tuple[float, float], ...] = (
    (60.0, 100.0),
    (300.0, 80.0),
    (900.0, 60.0),
    (1800.0, 40.0),
    (3600.0, 20.0),
)
_EXEC_TIME_FLOOR_SCORE = 5.0

# uptime bands on heartbeat age for an ONLINE miner: (max age seconds, score).
# The first bound is the dispatch "online" bar itself; staler heartbeats decay.
# A non-ONLINE status or a missing heartbeat floors at _UPTIME_OFFLINE_SCORE.
_UPTIME_ONLINE_BANDS: tuple[tuple[float, float], ...] = (
    (float(_MINER_ONLINE_HEARTBEAT_CUTOFF_SECONDS), 100.0),
    (900.0, 70.0),
    (3600.0, 40.0),
)
_UPTIME_STALE_SCORE = 15.0
_UPTIME_OFFLINE_SCORE = 10.0

# uptime accumulated path (REP-UPTIME-1): MinerUptimeSampler writes one
# MinerUptimeSample per miner per COORDINATOR_UPTIME_SAMPLE_INTERVAL_SECONDS
# bucket; the derivation prefers the measured online fraction over the
# trailing window once a miner has enough samples, and falls back to the
# point-in-time snapshot below that.
_UPTIME_WINDOW_SECONDS = 24 * 60 * 60  # trailing day
# ≈30 min of history at the default 60 s sampler cadence — enough that one
# missed/restarted bucket cannot dominate the measured fraction, few enough
# that a freshly registered miner reaches it within the hour.
_UPTIME_MIN_WINDOW_SAMPLES = 30

# verified_hw tiers: a GPURegistry row bound to an on-chain energy resource_id
# is the strongest hardware evidence the database holds; an unbound listing is
# self-declared specs only.
_VERIFIED_HW_RESOURCE_BOUND_SCORE = 100.0
_VERIFIED_HW_LISTING_SCORE = 60.0

# Weighted mean over ok subscores; renormalized over whichever are present.
_SUBSCORE_WEIGHTS: dict[str, float] = {
    "success_rate": 0.40,
    "settlement_rate": 0.25,
    "exec_time": 0.20,
    "uptime": 0.10,
    "verified_hw": 0.05,
}


def _to_utc(dt: datetime | None) -> datetime | None:
    """Make a datetime timezone-aware for comparison; SQLite returns naive datetimes."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _to_naive_utc(dt: datetime) -> datetime:
    """Make a datetime naive UTC for comparison with stored timestamps."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def _ok_subscore(score: float, samples: int, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"score": round(score, 2), "samples": samples, "status": "ok", "detail": detail}


def _insufficient_subscore(samples: int, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"score": None, "samples": samples, "status": "insufficient_data", "detail": detail}


def _gated_rate(numerator: int, denominator: int, detail: dict[str, Any]) -> dict[str, Any]:
    """score = numerator/denominator*100, gated by MIN_SAMPLES on the denominator."""
    if denominator < MIN_SAMPLES:
        return _insufficient_subscore(denominator, detail)
    return _ok_subscore(100.0 * numerator / denominator, denominator, detail)


@dataclass
class ProviderIdentity:
    """The resolved provider: which job rows and miner rows belong to it.

    ``miner_ids`` holds the *resolved* ``Miner.id`` values (seed + wallet
    closure). The raw ``provider_key`` is deliberately not here — callers that
    match rows probe ``miner_ids | {key}`` so historical rows referencing
    unregistered ids still count, while ``resolved_miner_ids`` in the response
    echoes only real miner identities.
    """

    miner_ids: set[str] = field(default_factory=set)
    wallet_addresses: set[str] = field(default_factory=set)  # lowercase canonical 0x
    miners: list[Miner] = field(default_factory=list)
    key_kind: str = "unknown"  # "wallet_address" | "miner_id" | "unknown"

    def match_miner_ids(self, key: str) -> set[str]:
        """Miner-id values to match ``Job.assigned_miner_id``/``GPURegistry.miner_id`` against."""
        return self.miner_ids | {key}


def _wallet_cluster(seed_ids: set[str], by_id: dict[str, Miner], wallet_to_miners: dict[str, list[str]]) -> set[str]:
    """Closure over shared payout wallets.

    Miners sharing one payout wallet are the same provider entity
    (re-registrations, split identities). Wallet-sharing clusters are tiny.
    """
    resolved_ids = set(seed_ids)
    queue = list(seed_ids)
    while queue:
        node = by_id.get(queue.pop())
        if node is None:
            continue
        w = miner_wallet_address(node)
        if not w:
            continue
        for other_id in wallet_to_miners.get(canonical_address(w).lower(), ()):
            if other_id not in resolved_ids:
                resolved_ids.add(other_id)
                queue.append(other_id)
    return resolved_ids


def _resolve_identity(session: Session, provider_key: str) -> ProviderIdentity:
    """Resolve a provider key to the miner/wallet identity cluster behind it.

    See the module docstring for the OR + wallet-binding semantics. The miner
    table is scanned once — it is bounded by the registered-provider count and
    ``capabilities.wallet_address`` lives in JSON with no portable index.
    """
    key = provider_key.strip()
    wallet_like = looks_like_wallet_address(key)
    key_wallet = canonical_address(key) if wallet_like else None

    # #3864: only id/capabilities/status/last_heartbeat are read below and by
    # _uptime — defer the extra_metadata JSON blob so the full Miner table
    # scan does not drag it into memory per request. (the ignore: sqlmodel
    # types the Mapped column as its python dict type, which defer()'s stub
    # rejects — same workaround as the queued-job scan in services/jobs.py)
    all_miners = list(
        session.scalars(select(Miner).options(defer(Miner.extra_metadata))).all()  # type: ignore[arg-type]
    )
    by_id = {m.id: m for m in all_miners}
    wallet_to_miners: dict[str, list[str]] = {}
    for m in all_miners:
        w = miner_wallet_address(m)
        if w:
            wallet_to_miners.setdefault(canonical_address(w).lower(), []).append(m.id)

    # Seeds: the key itself as a miner id, plus every miner declaring the
    # queried wallet as its payout address.
    seed_ids: set[str] = set()
    if key in by_id:
        seed_ids.add(key)
    if key_wallet is not None:
        seed_ids.update(wallet_to_miners.get(key_wallet.lower(), ()))

    resolved_ids = _wallet_cluster(seed_ids, by_id, wallet_to_miners)

    miners = [by_id[i] for i in resolved_ids if i in by_id]
    wallets = {canonical_address(w).lower() for m in miners if (w := miner_wallet_address(m))}
    if key_wallet is not None:
        wallets.add(key_wallet.lower())

    kind = "wallet_address" if wallet_like else ("miner_id" if key in by_id else "unknown")
    return ProviderIdentity(
        miner_ids=resolved_ids,
        wallet_addresses=wallets,
        miners=miners,
        key_kind=kind,
    )


def _provider_address_spellings(session: Session, identity: ProviderIdentity, key: str) -> set[str]:
    """Exact ``Job.provider_address`` spellings belonging to this provider.

    ``provider_address`` is indexed but stores whichever case the offer payload
    used, so canonical (EIP-55/lowercase) matching cannot happen in SQL. The
    set of distinct payee spellings is small (one per provider), so we scan it
    and filter with :func:`same_address`, then match jobs by exact spelling —
    keeping the job query on the index instead of a ``lower()`` table scan.
    """
    spellings = {
        a
        for a in session.scalars(select(Job.provider_address).where(col(Job.provider_address).is_not(None)).distinct()).all()
        if a
    }
    probes = {key, *identity.wallet_addresses}
    return {a for a in spellings if any(same_address(a, p) for p in probes)}


def _provider_jobs(session: Session, identity: ProviderIdentity, key: str) -> list[_ProviderJobRow]:
    """The provider's most recent jobs as a scalar projection (#3864).

    The entity select defers the megabyte-class JSON columns
    (``payload`` body, ``result``, ``receipt``, ``constraints``,
    ``energy_quote_snapshot``) so they never leave the database; the only
    blob field derivation needs — ``payload["type"]`` for ``exec_time``'s
    ``gpu_compute`` exclusion — is extracted as a scalar column. Each row
    is then reduced to :class:`_ProviderJobRow`, so nothing downstream can
    accidentally lazy-load a deferred document.
    """
    addr_spellings = _provider_address_spellings(session, identity, key)
    conditions = [col(Job.assigned_miner_id).in_(identity.match_miner_ids(key))]
    if addr_spellings:
        conditions.append(col(Job.provider_address).in_(addr_spellings))
    # (the ignores: sqlmodel types these Mapped columns as their python dict
    # type, which defer()'s stub rejects — same workaround as the
    # queued-job scan's blob_defers in infrastructure/services/jobs.py)
    rows = session.execute(
        select(Job, Job.payload["type"].as_string().label("payload_type"))
        .options(
            defer(Job.payload),  # type: ignore[arg-type]
            defer(Job.result),  # type: ignore[arg-type]
            defer(Job.receipt),  # type: ignore[arg-type]
            defer(Job.constraints),  # type: ignore[arg-type]
            defer(Job.energy_quote_snapshot),  # type: ignore[arg-type]
        )
        .where(or_(*conditions))
        .order_by(desc(col(Job.requested_at)))
        .limit(_MAX_PROVIDER_JOBS)
    ).all()
    return [
        _ProviderJobRow(
            state=job.state,
            payment_id=job.payment_id,
            started_at=job.started_at,
            completed_at=job.completed_at,
            payload={"type": payload_type} if payload_type is not None else {},
        )
        for job, payload_type in rows
    ]


def _success_rate(jobs: Sequence[_SubscoreJobRow]) -> dict[str, Any]:
    terminal = [j for j in jobs if (j.state or "").upper() in _TERMINAL_JOB_STATES]
    completed = sum(1 for j in terminal if (j.state or "").upper() == _JOB_STATE_COMPLETED)
    failed = sum(1 for j in terminal if (j.state or "").upper() == "FAILED")
    expired = sum(1 for j in terminal if (j.state or "").upper() == "EXPIRED")
    detail = {
        "terminal_jobs": len(terminal),
        "completed": completed,
        "failed": failed,
        "expired": expired,
        "non_terminal_excluded": len(jobs) - len(terminal),
    }
    return _gated_rate(completed, len(terminal), detail)


def _settlement_rate(jobs: Sequence[_SubscoreJobRow], payments: dict[str, JobPayment]) -> dict[str, Any]:
    terminal = 0
    released = 0
    refunded = 0
    settlement_failed = 0
    jobs_without_payment = 0
    non_terminal_payments = 0
    for job in jobs:
        payment = payments.get(job.payment_id) if job.payment_id else None
        if payment is None:
            jobs_without_payment += 1
            continue
        status = (payment.status or "").strip().lower()
        if status not in _SETTLEMENT_TERMINAL_STATES:
            non_terminal_payments += 1
            continue
        terminal += 1
        if status == _SETTLEMENT_RELEASED:
            released += 1
        elif status == "refunded":
            refunded += 1
        else:
            settlement_failed += 1
    detail = {
        "terminal_payments": terminal,
        "released": released,
        "refunded": refunded,
        "settlement_failed": settlement_failed,
        "jobs_without_payment": jobs_without_payment,
        "non_terminal_payments": non_terminal_payments,
    }
    return _gated_rate(released, terminal, detail)


def _exec_time(jobs: Sequence[_SubscoreJobRow]) -> dict[str, Any]:
    durations: list[float] = []
    skipped_rentals = 0
    missing_timestamps = 0
    negative_skew = 0
    for job in jobs:
        if (job.state or "").upper() != _JOB_STATE_COMPLETED:
            continue
        payload = job.payload if isinstance(job.payload, dict) else {}
        if payload.get("type") == _RENTAL_JOB_TYPE:
            skipped_rentals += 1
            continue
        started = _to_utc(job.started_at)
        completed = _to_utc(job.completed_at)
        if started is None or completed is None:
            missing_timestamps += 1
            continue
        seconds = (completed - started).total_seconds()
        if seconds < 0:
            negative_skew += 1
            continue
        durations.append(seconds)
    detail = {
        "avg_duration_seconds": round(sum(durations) / len(durations), 3) if durations else None,
        "rental_jobs_excluded": skipped_rentals,
        "missing_timestamps": missing_timestamps,
        "negative_duration_skew": negative_skew,
    }
    if len(durations) < MIN_SAMPLES:
        return _insufficient_subscore(len(durations), detail)
    avg = sum(durations) / len(durations)
    score = _EXEC_TIME_FLOOR_SCORE
    for bound, band_score in _EXEC_TIME_BANDS:
        if avg <= bound:
            score = band_score
            break
    return _ok_subscore(score, len(durations), detail)


def _uptime_window_samples(session: Session, miner_ids: list[str], now: datetime) -> dict[str, list[MinerUptimeSample]]:
    """Uptime samples for ``miner_ids`` inside the trailing ``_UPTIME_WINDOW_SECONDS``."""
    if not miner_ids:
        return {}
    window_start = _to_naive_utc(now - timedelta(seconds=_UPTIME_WINDOW_SECONDS))
    window_end = _to_naive_utc(now)
    rows = session.scalars(
        select(MinerUptimeSample).where(
            col(MinerUptimeSample.miner_id).in_(miner_ids),
            col(MinerUptimeSample.sampled_at) >= window_start,
            col(MinerUptimeSample.sampled_at) <= window_end,
        )
    ).all()
    grouped: dict[str, list[MinerUptimeSample]] = {}
    for row in rows:
        grouped.setdefault(row.miner_id, []).append(row)
    return grouped


def _uptime(session: Session, miners: list[Miner], now: datetime) -> dict[str, Any]:
    if not miners:
        return _insufficient_subscore(0, {"miners_evaluated": 0})
    window_samples = _uptime_window_samples(session, [m.id for m in miners], now)
    scored: list[tuple[tuple[float, dict[str, Any]], Miner]] = []
    accumulated = 0
    for miner in miners:
        samples = window_samples.get(miner.id, [])
        if len(samples) >= _UPTIME_MIN_WINDOW_SAMPLES:
            accumulated += 1
            scored.append((_accumulated_miner_uptime(miner, samples, now), miner))
        else:
            scored.append((_miner_uptime_score(miner, now), miner))
    (best_score, best_detail), best_miner = max(scored, key=lambda pair: pair[0][0])
    detail = {
        "miners_evaluated": len(miners),
        "best_miner_id": best_miner.id,
        "best_miner_status": (best_miner.status or "").upper(),
        "best_heartbeat_age_seconds": best_detail.get("heartbeat_age_seconds"),
        "window_seconds": _UPTIME_WINDOW_SECONDS,
        "min_window_samples": _UPTIME_MIN_WINDOW_SAMPLES,
        "accumulated_miners": accumulated,
        "point_in_time_miners": len(miners) - accumulated,
        "best_miner_basis": best_detail.get("basis", "point_in_time"),
        # Per-miner window counts behind an accumulated best score; null when
        # the best miner was scored point-in-time.
        "best_miner_window_samples": best_detail.get("window_samples"),
        "best_miner_window_online_samples": best_detail.get("window_online_samples"),
        "point_in_time": accumulated == 0,
    }
    return _ok_subscore(best_score, len(miners), detail)


def _accumulated_miner_uptime(miner: Miner, samples: list[MinerUptimeSample], now: datetime) -> tuple[float, dict[str, Any]]:
    """Score one miner from its recorded availability samples (REP-UPTIME-1)."""
    total = len(samples)
    online = sum(1 for s in samples if s.online)
    heartbeat = _to_utc(miner.last_heartbeat)
    age = (now - heartbeat).total_seconds() if heartbeat is not None else None
    detail = {
        "miner_id": miner.id,
        "basis": "accumulated",
        "window_samples": total,
        "window_online_samples": online,
        "window_seconds": _UPTIME_WINDOW_SECONDS,
        "miner_status": (miner.status or "").upper(),
        "heartbeat_age_seconds": round(age, 3) if age is not None else None,
    }
    return 100.0 * online / total, detail


def _miner_uptime_score(miner: Miner, now: datetime) -> tuple[float, dict[str, Any]]:
    """Score one miner's *current* availability — not historical uptime."""
    status = (miner.status or "").upper()
    heartbeat = _to_utc(miner.last_heartbeat)
    age = (now - heartbeat).total_seconds() if heartbeat is not None else None
    detail = {
        "miner_id": miner.id,
        "basis": "point_in_time",
        "miner_status": status,
        "heartbeat_age_seconds": round(age, 3) if age is not None else None,
    }
    if status != "ONLINE":
        return _UPTIME_OFFLINE_SCORE, detail
    if age is None:
        return _UPTIME_STALE_SCORE, detail
    for bound, score in _UPTIME_ONLINE_BANDS:
        if age <= bound:
            return score, detail
    return _UPTIME_STALE_SCORE, detail


def _verified_hw(gpu_rows: list[GPURegistry]) -> dict[str, Any]:
    samples = len(gpu_rows)
    detail = {
        "registry_listings": samples,
        "resource_bound_listings": sum(1 for g in gpu_rows if g.resource_id),
        "evidence": "gpu_registry_listing",
    }
    if samples == 0:
        return _insufficient_subscore(0, detail)
    resource_bound = any(g.resource_id for g in gpu_rows)
    score = _VERIFIED_HW_RESOURCE_BOUND_SCORE if resource_bound else _VERIFIED_HW_LISTING_SCORE
    return _ok_subscore(score, samples, detail)


def _composite(subscores: dict[str, dict[str, Any]]) -> float | None:
    """Weighted mean of ok subscores, weights renormalized over those present."""
    total_weight = 0.0
    weighted = 0.0
    for name, weight in _SUBSCORE_WEIGHTS.items():
        sub = subscores.get(name)
        if sub is None or sub["status"] != "ok" or sub["score"] is None:
            continue
        total_weight += weight
        weighted += weight * sub["score"]
    if total_weight == 0.0:
        return None
    return round(weighted / total_weight, 2)


class ProviderSubscoreService:
    """Derive measurable subscores for one provider key (#3135)."""

    def __init__(self, session: Session):
        self.session = session

    def derive(self, provider_key: str) -> dict[str, Any]:
        """Compute all five subscores plus the performance composite."""
        key = (provider_key or "").strip()
        identity = _resolve_identity(self.session, key)
        jobs = _provider_jobs(self.session, identity, key)

        payment_ids = {j.payment_id for j in jobs if j.payment_id}
        payments: dict[str, JobPayment] = {}
        if payment_ids:
            payments = {
                p.id: p for p in self.session.scalars(select(JobPayment).where(col(JobPayment.id).in_(payment_ids))).all()
            }

        gpu_rows: list[GPURegistry] = []
        match_ids = identity.match_miner_ids(key)
        if match_ids:
            gpu_rows = list(self.session.scalars(select(GPURegistry).where(col(GPURegistry.miner_id).in_(match_ids))).all())

        subscores = {
            "success_rate": _success_rate(jobs),
            "settlement_rate": _settlement_rate(jobs, payments),
            "exec_time": _exec_time(jobs),
            "uptime": _uptime(self.session, identity.miners, datetime.now(UTC)),
            "verified_hw": _verified_hw(gpu_rows),
        }
        return {
            "provider_key": key,
            "provider_kind": identity.key_kind,
            "resolved_miner_ids": sorted(identity.miner_ids),
            "resolved_wallet_addresses": sorted(identity.wallet_addresses),
            "subscores": subscores,
            "performance_score": _composite(subscores),
            "min_samples": MIN_SAMPLES,
            "jobs_evaluated": len(jobs),
        }


__all__ = [
    "MIN_SAMPLES",
    "ProviderIdentity",
    "ProviderSubscoreService",
    "_SUBSCORE_WEIGHTS",
]
