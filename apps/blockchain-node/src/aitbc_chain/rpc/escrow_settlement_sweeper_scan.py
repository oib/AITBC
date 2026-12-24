"""Scan/decision layer for the escrow settlement sweeper (#1860 pure-move split).

``aitbc_chain.rpc.escrow_settlement_sweeper`` re-exports every name defined
here and keeps the submit/orchestration half of each pass plus the sweeper
lifecycle. The split is monkeypatch-safe: every function that reads a
module global tests patch on ``escrow_settlement_sweeper``
(``session_scope``, ``_proposer_pending_txs``, the failure dicts,
``get_escrow_manager``) stayed in that module, so ``ess.X`` patches keep
reaching the code that reads them.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from datetime import UTC, datetime
from typing import NamedTuple

from sqlmodel import col, select

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.network import SharedHttpClient

from .escrow_lock_binding import energy_terms_match_row

from ..contracts.escrow import DEFAULT_FEE_BPS, recompute_release_proofs, row_state_for
from ..contracts.escrow_txn import escrow_row_lock
from ..logger import get_logger
from ..mempool import mempool_response_tx_hash
from ..models import Escrow, Transaction
from .escrow_routes import _chain_id, _HUB_RPC_URL

# Keep the original logger name so log records are unchanged by the split.
_logger = get_logger("aitbc_chain.rpc.escrow_settlement_sweeper")


# The same threshold the companion operations textfile exporter uses,
# so a leg the sweeper demotes is a leg the detector would also flag, and vice
# versa. Deliberately below the 3600 s mempool TTL: demotion is gated on the
# proposer-mempool probe, so a still-pending tx is never treated as dead.
_MAX_AGE_SECONDS = 900

# #4432: /rpc/mempool clamps limit to 500 — asking for 2000 left the
# count>=LIMIT truncation guards dead (count can never reach 2000) and let a
# partial window read as the complete mempool. 500 is the real cap; a full
# window is "cannot tell" and both probes fail closed on it.
_MEMPOOL_PROBE_LIMIT = 500

_SETTLED_STATUSES = ("released", "refunded", "settlement_failed")


def _where_tx_confirmed(stmt):
    """#3156: restrict a ``Transaction`` select to rows whose apply
    succeeded — ``status='confirmed'``. Leg-membership readers use this:
    a ``failed`` leg carries a ``block_height`` but moved no value, and a
    ``rejected`` leg is a durable dead letter; neither is a settlement
    leg. Height stays visible to the callers' own floor gates — a
    confirmed leg with NULL height must still trip ``null_settlement_height``
    fail-closed, not vanish."""
    return stmt.where(Transaction.status == "confirmed")


def _where_money_sealed(stmt):
    """#3156: the SQL twin of ``aitbc.utils.tx_status.tx_sealed_for_money``
    for "did this hash land" probes — ``status='confirmed'`` AND a
    ``block_height``. Used where the question is landing proof, not leg
    membership."""
    return _where_tx_confirmed(stmt).where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]


def _proposer_rpc_url() -> str:
    """The proposer's RPC URL: ``HUB_BLOCKCHAIN_RPC_URL`` where set, else the
    settlement routes' hub URL. ``HUB_BLOCKCHAIN_RPC_URL`` conventionally
    carries the ``/rpc`` suffix; accept a bare base URL too."""
    raw = (os.getenv("HUB_BLOCKCHAIN_RPC_URL") or "").rstrip("/")
    if not raw:
        return _HUB_RPC_URL
    return raw if raw.endswith("/rpc") else f"{raw}/rpc"


def _mark_age_seconds(mark: datetime, now: datetime) -> float:
    if mark.tzinfo is None:
        mark = mark.replace(tzinfo=UTC)
    return (now - mark).total_seconds()


async def _proposer_pending_hashes() -> set[str] | None:
    """tx_hashes currently in the proposer's mempool; ``None`` on probe failure.

    ``None`` fails the demote closed — a leg may only be presumed dead when
    the proposer's mempool was actually read completely and the hash was
    absent. A truncated answer (count at the limit) is a failure too: the
    unseen tail could hold exactly the hash being judged.
    """
    try:
        resp = await SharedHttpClient.get(
            f"{_proposer_rpc_url()}/mempool?chain_id={_chain_id()}&limit={_MEMPOOL_PROBE_LIMIT}",
            timeout=10.0,
        )
        if resp.status_code != 200:
            _logger.warning("settlement sweeper: proposer mempool probe returned %s", resp.status_code)
            return None
        body = resp.json() or {}
        count = body.get("count")
        if not isinstance(count, int) or count >= _MEMPOOL_PROBE_LIMIT:
            _logger.warning(
                "settlement sweeper: proposer mempool answer truncated or malformed (count=%r)",
                count,
            )
            return None
        txs = body.get("transactions", [])
        if not isinstance(txs, list):
            _logger.warning("settlement sweeper: proposer mempool transactions malformed (%r)", type(txs))
            return None
        # /mempool returns each pending entry's submitted body plus the
        # stored tx_hash (#3875): read the field — it is the mempool table's
        # primary key and matches the hash the submit response returned —
        # and only fall back to the canonical recompute for older nodes.
        # An unhashable body must not silently empty the answer to "is my
        # leg still pending": fail closed like any other unreadable probe.
        return {mempool_response_tx_hash(tx) for tx in txs}
    # any RPC/parse failure alike: probe reports unreadable
    except Exception as e:  # noqa: BLE001
        _logger.warning("settlement sweeper: proposer mempool probe failed: %s", e)
        return None


def _sealed_by_hashes(session, hashes: set[str]) -> dict[str, Transaction]:
    """One indexed probe: every stored claim hash that is actually sealed."""
    if not hashes:
        return {}
    found = session.exec(
        _where_money_sealed(select(Transaction).where(Transaction.tx_hash.in_(hashes)))  # type: ignore[attr-defined]
    )
    return {tx.tx_hash: tx for tx in found}


def _sealed_settlement_legs(session, types: set[str]) -> dict[tuple[str, str], Transaction]:
    """Every sealed settlement row of the given types, keyed ``(job_id, tx_type)``,
    first per pair. Settlement rows are few and type-indexed, so one scan per
    tick feeds both the unmatched-leg probe and the locked-row adoption scan."""
    if not types:
        return {}
    resolved: dict[tuple[str, str], Transaction] = {}
    stmt = _where_money_sealed(select(Transaction).where(Transaction.type.in_(types)))  # type: ignore[attr-defined]
    for tx in session.exec(stmt):
        job_id = (tx.payload or {}).get("job_id")
        if isinstance(job_id, str) and (job_id, tx.type) not in resolved:
            resolved[(job_id, tx.type)] = tx
    return resolved


def _sealed_by_jobs(session, legs: list[tuple[str, str]]) -> dict[tuple[str, str], Transaction]:
    """One bounded probe for legs whose stored hash did not resolve: every
    sealed ``tx_type`` row for the types still in question, matched to
    ``(job_id, tx_type)`` in memory."""
    wanted = set(legs)
    return {pair: tx for pair, tx in _sealed_settlement_legs(session, {t for _, t in legs}).items() if pair in wanted}


def _claiming(row: Escrow, leg_status: str, mark) -> bool:
    return mark is not None or row.status == leg_status


def sweep_once(session, now: datetime, proposer_pending: set[str] | None) -> dict[str, int]:
    """Reconcile every settlement-claiming escrow row against the sealed table.

    Pure decision layer: all DB work goes through ``session`` and the caller
    supplies ``proposer_pending`` so the function is testable without HTTP.
    Returns counters for logging.
    """
    stats = {"rows": 0, "verified": 0, "demoted": 0, "remarked": 0, "hash_adopted": 0, "skipped_locked": 0}
    rows, sealed_map, by_job = _sweep_scan(session)
    for row in rows:
        stats["rows"] += 1
        _sweep_reconcile_row(session, row, sealed_map, by_job, now, proposer_pending, stats)
    return stats


def _sweep_scan(session):
    """Phase 1+2 of sweep_once: the claim rows, then every stored claim hash
    resolved against the sealed table plus one bounded job-id probe for legs
    still unresolved."""
    rows = session.exec(
        select(Escrow).where(
            (Escrow.released_at.is_not(None))  # type: ignore[union-attr]
            | (Escrow.refunded_at.is_not(None))  # type: ignore[union-attr]
            | Escrow.status.in_(_SETTLED_STATUSES)  # type: ignore[attr-defined]
        )
    ).all()

    # Phase 1: batch-resolve every stored claim hash against the sealed table.
    stored_hashes = {h for r in rows for h in (r.release_tx_hash, r.refund_tx_hash) if h}
    sealed_map = _sealed_by_hashes(session, stored_hashes)

    # One type-indexed scan per tick feeds both resolution paths below —
    # settlement rows are few, so the scan is cheap regardless of lock volume.
    sealed_legs = _sealed_settlement_legs(session, {"ESCROW_RELEASE", "ESCROW_REFUND"})

    # Phase 2: stored claim hashes that did not resolve fall back to the
    # job-id probe (a re-drive may have sealed under a different hash).
    by_job: dict[tuple[str, str], Transaction] = {}
    for r in rows:
        for tx_type, stored in (
            ("ESCROW_RELEASE", r.release_tx_hash),
            ("ESCROW_REFUND", r.refund_tx_hash),
        ):
            if (stored or "") not in sealed_map and (r.job_id, tx_type) in sealed_legs:
                by_job[(r.job_id, tx_type)] = sealed_legs[(r.job_id, tx_type)]

    # Phase 3 (#4503): locked-row adoption. The release/refund route marks a
    # row only when its seal gate sees the leg sealed inside the request; a
    # "pending" verdict answers 202 inflight and the design expects the caller
    # to re-drive. A caller that treats the inflight answer as terminal never
    # does — the leg seals on-chain seconds later while the row stays locked
    # forever, invisible to the claiming-rows scan above, and the owed-change
    # pass (which keys off released rows) never activates. Chain truth settles
    # this independent of caller behaviour: a sealed settlement leg naming the
    # job IS the settlement, and the re-mark path in _sweep_leg already heals
    # mark/hash/amount from it — the row only has to reach the scan. Rows with
    # no sealed leg (live or abandoned locks) never match the IN probe, so the
    # scan cost tracks real settlement activity, not lock volume.
    settled_jobs = {job_id for job_id, _ in sealed_legs}
    if settled_jobs:
        seen = {r.job_id for r in rows}
        adopted = session.exec(
            select(Escrow).where(
                Escrow.job_id.in_(settled_jobs),  # type: ignore[attr-defined]
                (Escrow.status == "locked") | Escrow.status.is_(None),  # type: ignore[attr-defined]
            )
        ).all()
        rows = list(rows)
        for r in adopted:
            if r.job_id in seen:
                continue
            seen.add(r.job_id)
            rows.append(r)
            for tx_type in ("ESCROW_RELEASE", "ESCROW_REFUND"):
                pair = (r.job_id, tx_type)
                if pair in sealed_legs and pair not in by_job:
                    by_job[pair] = sealed_legs[pair]
    return rows, sealed_map, by_job


def _sweep_reconcile_row(
    session, row: Escrow, sealed_map: dict, by_job: dict, now: datetime, proposer_pending, stats: dict
) -> None:
    # Serialise with the routes (#831): the same stripe flock the release/
    # refund path polls, then a refresh so a settlement that landed between
    # the SELECT and the lock is seen on fresh attributes. A contended row
    # is skipped this tick — the next pass catches it.
    with escrow_row_lock(session, row.job_id) as locked:
        if not locked:
            stats["skipped_locked"] += 1
            return
        session.refresh(row)
        changed = False
        for leg in (
            ("released_at", "release_tx_hash", "released_amount", "ESCROW_RELEASE", "released"),
            ("refunded_at", "refund_tx_hash", "refunded_amount", "ESCROW_REFUND", "refunded"),
        ):
            if _sweep_leg(row, leg, sealed_map, by_job, now, proposer_pending, stats):
                changed = True
        if not changed:
            return
        # Re-derive the single status from whatever legs still claim settled.
        if row.released_at is not None:
            row.status = "released"
        elif row.refunded_at is not None:
            row.status = "refunded"
        elif row.status in _SETTLED_STATUSES:
            row.status = "settlement_failed"
        # The lifecycle column follows the legs, not the status: a demoted row still
        # holds its funds (FUNDED) and a re-marked one is settled again.
        row.state = row_state_for(row.released_at, row.refunded_at)
        session.add(row)
        session.commit()


def _rekey_billed_leg(row: Escrow, old_hash: str, new_hash: str) -> None:
    """#2523: move a ``billed_legs`` entry from a dead envelope hash to the
    sealed leg hash so ``recompute_release_proofs`` can match it.

    Only entries keyed by the row's previously stored hash are touched —
    an entry already carrying the sealed hash means the route recorded
    the adoption itself, so nothing changes. Entries for genuinely dropped
    legs stay orphaned, exactly as before.
    """
    entries = getattr(row, "billed_legs", None) or []
    if not entries:
        return
    if any(isinstance(e, dict) and e.get("tx_hash") == new_hash for e in entries):
        return
    new_entries = []
    changed = False
    for entry in entries:
        if isinstance(entry, dict) and entry.get("tx_hash") == old_hash:
            entry = {**entry, "tx_hash": new_hash}
            changed = True
        new_entries.append(entry)
    if changed:
        # A fresh list, not the mutated-in-place original: the JSON column
        # only serializes on attribute assignment of a new value.
        row.billed_legs = new_entries


def _sweep_leg(row: Escrow, leg, sealed_map: dict, by_job: dict, now: datetime, proposer_pending, stats: dict) -> bool:
    """Reconcile one settlement leg of ``row`` against the sealed table.
    Returns True when the row was mutated (remark, amount heal, or demote)."""
    leg_mark, leg_hash, leg_amount, tx_type, leg_status = leg
    mark = getattr(row, leg_mark)
    stored = getattr(row, leg_hash)
    stored_sealed = sealed_map.get(stored) if stored else None
    leg_tx = stored_sealed or by_job.get((row.job_id, tx_type))
    if leg_tx is not None:
        mutated = False
        if mark is None:
            # Re-mark only: the leg was unmarked (demoted, status-only,
            # or hash-only claim) and its settlement is proven. Fill
            # the hash when absent or itself unsealed — a stored hash
            # that IS sealed is never overwritten.
            setattr(row, leg_mark, leg_tx.created_at)
            if stored_sealed is None and stored != leg_tx.tx_hash:
                setattr(row, leg_hash, leg_tx.tx_hash)
            stats["remarked"] += 1
            mutated = True
        else:
            # Verified healthy: the mark stands and the settlement is
            # sealed — nothing on the row is touched.
            stats["verified"] += 1
            if stored_sealed is None and stored != leg_tx.tx_hash:
                # #2523: the recorded hash is a dead envelope hash (the
                # submit response's pending hash, later dropped) while the
                # leg sealed under a different hash — adopt the sealed one
                # so the row stops serving a hash that never landed, and
                # re-key the matching billed entry so the fee proofs can
                # find it. A stored hash that IS sealed never reaches here.
                setattr(row, leg_hash, leg_tx.tx_hash)
                if tx_type == "ESCROW_RELEASE" and stored:
                    _rekey_billed_leg(row, stored, leg_tx.tx_hash)
                stats["hash_adopted"] += 1
                mutated = True
        if getattr(row, leg_amount) is None:
            # A sealed leg proves the amount too — marking only
            # time+hash leaves released rows in the change pass's
            # refunded_amount-IS-NULL scan forever, and a demote that
            # cleared the amount must heal when the leg seals.
            setattr(row, leg_amount, leg_tx.value or 0)
            mutated = True
        return mutated
    # Unsealed leg. Claimed by its timestamp mark or by status alone
    # (the detector's claim channels). A claim without a timestamp
    # cannot prove recency, so it is stale by definition — the
    # illegible-timestamp rule, mirrored.
    claimed = _claiming(row, leg_status, mark)
    stale = mark is None or _mark_age_seconds(mark, now) > _MAX_AGE_SECONDS
    if claimed and stale and proposer_pending is not None and (stored or "") not in proposer_pending:
        if mark is not None:
            setattr(row, leg_mark, None)
        if getattr(row, leg_amount) is not None:
            # The amount makes the same settlement claim as the mark:
            # a demoted leg proves it never sealed, so the amount must
            # not keep reporting money as moved (C21 I1).
            setattr(row, leg_amount, None)
        stats["demoted"] += 1
        return True
    return False


_ESCROW_TX_TYPES = ("ESCROW_LOCK", "ESCROW_RELEASE", "ESCROW_REFUND", "ESCROW_FEE_SWEEP")


class _FeeSweepCandidate(NamedTuple):
    job_id: str
    expected_units: int
    fee_bound_units: int


def _fee_sweep_pass_dry_run() -> bool:
    return os.getenv("ESCROW_FEE_SWEEP_PASS_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


def _fee_sweep_pass_enabled() -> bool:
    """The pass's own flag, split from ``ESCROW_FEE_SWEEP_ENABLED`` (the C16
    deploy note): that flag also gates the release-route retry, so enabling it
    to observe the pass would re-arm route emission with it. The pass arms on
    ``ESCROW_FEE_SWEEP_PASS_ENABLED`` alone."""
    return os.getenv("ESCROW_FEE_SWEEP_PASS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


async def _proposer_pending_txs() -> list[dict] | None:
    """Full mempool bodies from the proposer; ``None`` on probe failure.

    Sibling of _proposer_pending_hashes for callers that need sender/type,
    not just membership. Same fail-closed contract: non-200, an unreachable
    proposer, or a truncated answer all return None.
    """
    try:
        resp = await SharedHttpClient.get(
            f"{_proposer_rpc_url()}/mempool?chain_id={_chain_id()}&limit={_MEMPOOL_PROBE_LIMIT}",
            timeout=10.0,
        )
        if resp.status_code != 200:
            _logger.warning("fee-sweep pass: proposer mempool probe returned %s", resp.status_code)
            return None
        body = resp.json() or {}
        count = body.get("count")
        if not isinstance(count, int) or count >= _MEMPOOL_PROBE_LIMIT:
            _logger.warning(
                "fee-sweep pass: proposer mempool answer truncated or malformed (count=%r)",
                count,
            )
            return None
        txs = body.get("transactions")
        # Missing or mistyped "transactions" on a well-formed count is not an
        # empty mempool — it is an answer we cannot read; defer (C19).
        return txs if isinstance(txs, list) else None
    # any RPC/parse failure alike: probe reports unreadable
    except Exception as e:  # noqa: BLE001
        _logger.warning("fee-sweep pass: proposer mempool probe failed: %s", e)
        return None


def _new_leg_acc() -> dict:
    return {
        "lock_units": 0,
        "release_values": [],
        "release_legs": [],
        "refund_values": [],
        "refund_tx_hash": None,
        "swept_units": 0,
        "latest_settlement_at": None,
        "min_settlement_height": None,
    }


def _escrow_legs_by_job(session, job_ids: list[str]) -> dict[str, dict]:
    """All candidate jobs' sealed escrow txs in one scan, grouped by job_id.

    The per-job probes this replaces were O(cap × escrow_rows): payload.job_id
    carries no index, so each job's query index-scanned the whole ESCROW type
    range — a multi-second synchronous block on the single-worker RPC loop at
    100× chain size (D4). One type-indexed scan with the job_ids matched in
    memory is O(escrow_rows) once.

    Leg membership matches settlement_legs_from_chain exactly (D6): release
    and refund *values* count only on the oracle's action names, so a leg the
    oracle would ignore can never inflate the bound side of the fee proof.
    Settlement timing and height still see every non-lock leg — a
    mismatched-action leg is settlement activity for floor/grace purposes
    either way.
    """
    wanted = set(job_ids)
    jid = Transaction.payload["job_id"].as_string()
    # #3502/#3156: parity with settlement_legs_from_chain — only confirmed
    # applies moved value; a rejected row must not feed the fee/change
    # proofs.
    stmt = _where_tx_confirmed(
        select(Transaction).where(
            Transaction.type.in_(_ESCROW_TX_TYPES),  # type: ignore[attr-defined]
            jid.in_(wanted),
        )
    )
    by_job: dict[str, dict] = {}
    for tx in session.exec(stmt):
        job_id = (tx.payload or {}).get("job_id")
        if not isinstance(job_id, str) or job_id not in wanted:
            continue
        legs = by_job.setdefault(job_id, _new_leg_acc())
        _accumulate_escrow_leg(legs, tx)
    return by_job


def _accumulate_escrow_leg(legs: dict, tx: Transaction) -> None:
    at = tx.created_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if tx.type == "ESCROW_LOCK":
        legs["lock_units"] += tx.value or 0
        return
    action = (tx.payload or {}).get("action")
    if tx.type == "ESCROW_RELEASE" and action == "escrow_release":
        legs["release_values"].append(tx.value or 0)
        # #3946: parity with _accumulate_settlement_leg — the signed payload's
        # billed gross is the chain-truth fallback when the row's billed_legs
        # write never landed; the fee/change proofs read it off the leg.
        billed = (tx.payload or {}).get("billed")
        leg: dict = {"tx_hash": tx.tx_hash, "value": tx.value or 0}
        if isinstance(billed, int) and not isinstance(billed, bool) and billed > 0:
            leg["billed"] = billed
        legs["release_legs"].append(leg)
    elif tx.type == "ESCROW_REFUND" and action == "escrow_refund":
        legs["refund_values"].append(tx.value or 0)
        if tx.tx_hash:
            legs["refund_tx_hash"] = tx.tx_hash
    elif tx.type == "ESCROW_FEE_SWEEP":
        legs["swept_units"] += tx.value or 0
    if at is not None and (legs["latest_settlement_at"] is None or at > legs["latest_settlement_at"]):
        legs["latest_settlement_at"] = at
    h = tx.block_height
    if h is not None and (legs["min_settlement_height"] is None or h < legs["min_settlement_height"]):
        legs["min_settlement_height"] = h


def _floor_eligible_job_ids(
    session,
    min_height: int,
    after_job_id: str,
    limit: int,
    through_job_id: str | None = None,
) -> list[str]:
    """Distinct job_ids with a sealed settlement leg at or above the floor,
    job_id-ordered past ``after_job_id``, capped at ``limit``.

    ``through_job_id`` bounds the window from above (inclusive) — the ring's
    wrap-around refill uses it so a job sitting past the watermark is never
    returned twice by the two halves of one pass (D1).

    Discovery runs on the tx table — the same source the residue is derived
    from — so rows that can never be candidates (every leg below the floor)
    cannot consume the per-pass cap.
    """
    jid = Transaction.payload["job_id"].as_string()
    stmt = (
        select(jid)
        .where(Transaction.type.in_(("ESCROW_RELEASE", "ESCROW_REFUND")))  # type: ignore[attr-defined]
        .where(Transaction.status == "confirmed")
        .where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]
        .where(Transaction.block_height >= min_height)  # type: ignore[operator]
    )
    if after_job_id:
        stmt = stmt.where(jid > after_job_id)
    if through_job_id is not None:
        stmt = stmt.where(jid <= through_job_id)
    stmt = stmt.distinct().order_by(jid).limit(limit)
    return [str(j) for j in session.exec(stmt) if j]


def _count_unproven_defer(stats: dict[str, int], job_id: str, baseline: Collection[str]) -> None:
    """#2604: a job_id recorded in the unproven baseline counts under its own
    result so the Escrow*UnprovenRows alerts (which watch
    ``deferred_unproven``) see only rows outside the recorded baseline."""
    stats["deferred_unproven_baseline" if job_id in baseline else "deferred_unproven"] += 1


def fee_sweep_candidates(
    session,
    now: datetime,
    *,
    max_jobs: int,
    grace_seconds: int,
    min_height: int,
    after_job_id: str = "",
    unproven_baseline: Collection[str] = (),
) -> tuple[list[_FeeSweepCandidate], dict[str, int], str]:
    """Pick sweep-eligible jobs purely from sealed chain legs.

    Bounded to ``max_jobs`` floor-eligible jobs per pass, examined in
    job_id order starting after ``after_job_id`` and wrapping around — the
    watermark ring guarantees every eligible job is inspected once per
    cycle regardless of how many exist. Returns (candidates, stats,
    next_watermark). Residue and the fee-only bound are computed here;
    the custody/pending gates are async and live in _fee_sweep_pass_once.
    """
    stats = {
        "candidates": 0,
        "no_residue": 0,
        "skipped_floor": 0,
        "no_row": 0,
        "no_lock": 0,
        "deferred_grace": 0,
        "deferred_unproven": 0,
        "deferred_unproven_baseline": 0,
        "deferred_change_pending": 0,
    }
    ids = _floor_eligible_job_ids(session, min_height, after_job_id, max_jobs)
    if len(ids) < max_jobs and after_job_id:
        # Reached the end of the ring: wrap to the start and fill the pass,
        # bounded above by the watermark so nothing is examined twice (D1).
        ids += _floor_eligible_job_ids(session, min_height, "", max_jobs - len(ids), through_job_id=after_job_id)
    next_watermark = ids[-1] if ids else ""
    rows_by_id = {
        r.job_id: r
        for r in session.exec(select(Escrow).where(Escrow.job_id.in_(ids))).all()  # type: ignore[attr-defined]
    }
    legs_by_id = _escrow_legs_by_job(session, ids)
    candidates: list[_FeeSweepCandidate] = []
    for job_id in ids:
        row = rows_by_id.get(job_id)
        if row is None:
            # Chain legs without an escrow row are invisible without a stat —
            # a rebuilt node's whole history reads that way (D3).
            stats["no_row"] += 1
            continue
        legs = legs_by_id.get(job_id) or _new_leg_acc()
        # Mixed-height jobs can surface here via a post-floor leg — a job
        # with ANY settlement leg below the floor stays off-limits.
        if legs["min_settlement_height"] is None or legs["min_settlement_height"] < min_height:
            stats["skipped_floor"] += 1
            continue
        if legs["lock_units"] <= 0:
            # Settlement legs but no ESCROW_LOCK-type leg (foreign-typed lock,
            # import anomaly) — previously read as a silent no_residue (D5).
            stats["no_lock"] += 1
            continue
        latest = legs["latest_settlement_at"]
        if latest is not None and (now - latest).total_seconds() < grace_seconds:
            stats["deferred_grace"] += 1
            continue
        # The release/refund value lists are action-matched (D6), so their
        # sums are exactly what the settlement oracle reports — never row
        # columns.
        expected = legs["lock_units"] - sum(legs["release_values"]) - sum(legs["refund_values"]) - legs["swept_units"]
        if expected <= 0:
            stats["no_residue"] += 1
            continue
        # Fee-only proof (A7): recompute the route's own fee rule from the
        # billed gross it recorded per release leg — the inversion this
        # replaces could never prove protected bumps or floor-rounded
        # billings. Anything the recompute cannot match defers, never guesses.
        bps = row.energy_fee_basis_points if row.energy_fee_basis_points is not None else DEFAULT_FEE_BPS
        proof = recompute_release_proofs(
            legs["release_legs"],
            row.billed_legs,
            fee_bps=bps,
            protected=bool(row.protected),
            credit_units=row.energy_provider_credit_units,
            net_floor_units=row.energy_net_floor_units,
            lock_units=legs["lock_units"],
        )
        fee_bound = proof[1] if proof else None
        if fee_bound is None:
            _count_unproven_defer(stats, job_id, unproven_baseline)
            continue
        if expected > fee_bound:
            # The proof holds but custody carries more than the withheld
            # fee: the excess is owed change the change pass has not paid
            # (or a legacy row it cannot prove). Provable, just not
            # sweepable — "unproven" would alert on a healthy transient row.
            stats["deferred_change_pending"] += 1
            continue
        candidates.append(_FeeSweepCandidate(job_id, expected, fee_bound))
        stats["candidates"] += 1
    return candidates, stats, next_watermark


def _pending_blocks_authority(pending: list[dict], authority: str) -> bool:
    # Mempool entries are the submitted tx dicts verbatim — the sender key
    # is "from" (mempool._tx_sender accepts "from" or "sender"); reading
    # "sender" alone matches nothing real.
    return any(
        str(tx.get("from") or tx.get("sender") or "").lower() == authority or str(tx.get("type") or "").startswith("ESCROW_")
        for tx in pending
    )


def _count_fee_pass(stats: dict[str, int]) -> None:
    try:
        from ..metrics import escrow_fee_sweep_pass_total

        # Heartbeat: one "tick" per executed pass run — an idle pass still
        # proves it is alive; its absence means dead or flag-disabled.
        escrow_fee_sweep_pass_total.labels(result="tick").inc()
        for result, n in stats.items():
            if n:
                escrow_fee_sweep_pass_total.labels(result=result).inc(n)
    # metrics must never break the pass
    except Exception as e:  # noqa: BLE001
        _logger.debug("fee-sweep metrics emit failed: %s", e)


class _ChangeCandidate(NamedTuple):
    job_id: str
    buyer_address: str
    provider_address: str
    owed_units: int
    custody_units: int


def _change_pass_enabled() -> bool:
    return os.getenv("ESCROW_CHANGE_PASS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _change_pass_dry_run() -> bool:
    return os.getenv("ESCROW_CHANGE_PASS_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


def _released_unmarked_job_ids(session, after_job_id: str, limit: int, through_job_id: str | None = None) -> list[str]:
    """job_ids of released escrows whose refund is still unmarked, ordered.

    Same ring mechanics as the fee pass's floor-eligible scan: the watermark
    bounds the window so every row is inspected once per cycle.
    """
    stmt = (
        select(Escrow.job_id)
        .where(Escrow.released_at.is_not(None))  # type: ignore[union-attr]
        # #3980: a stored 0 on a released row is the chain-rebuild shape of
        # "no refund yet" (``settlement_legs_from_chain`` initialises the sum
        # at 0 and pre-#3980 writers copied it verbatim), semantically the
        # same as NULL. Excluding it stranded provable residue: the manual
        # residue route refuses provable rows *because* the automatic passes
        # own them, yet this scan never saw them. A genuine refund always
        # moves value, so a real refund mark is never 0.
        .where((Escrow.refunded_amount.is_(None)) | (Escrow.refunded_amount == 0))  # type: ignore[union-attr]
    )
    if after_job_id:
        stmt = stmt.where(Escrow.job_id > after_job_id)
    if through_job_id is not None:
        stmt = stmt.where(Escrow.job_id <= through_job_id)
    stmt = stmt.order_by(Escrow.job_id).limit(limit)
    return [jid for jid in session.exec(stmt) if isinstance(jid, str)]


def change_owed_candidates(
    session,
    now: datetime,
    *,
    max_jobs: int,
    min_height: int,
    after_job_id: str = "",
    unproven_baseline: Collection[str] = (),
) -> tuple[list[_ChangeCandidate], dict[str, int], str]:
    """Pick released rows with provable owed change, from sealed legs only.

    Owed = lock − Σbilled − Σrefund, with billed proven per release leg by
    ``recompute_release_proofs`` (A7 — the recorded-billed recompute, not the
    old inversion). Rows without recorded billed, unpaired legs, or a
    recompute mismatch defer unproven. A sealed refund leg heals the row
    mark here — marking off chain truth, so a crash between submission and
    seal re-derives correctly on restart.
    Returns (candidates, stats, next_watermark).
    """
    stats = {
        "marked": 0,
        "no_owed": 0,
        "no_legs": 0,
        "skipped_floor": 0,
        "deferred_unproven": 0,
        "deferred_unproven_baseline": 0,
    }
    ids = _released_unmarked_job_ids(session, after_job_id, max_jobs)
    if len(ids) < max_jobs and after_job_id:
        ids += _released_unmarked_job_ids(session, "", max_jobs - len(ids), through_job_id=after_job_id)
    next_watermark = ids[-1] if ids else ""
    rows_by_id = {
        r.job_id: r
        for r in session.exec(select(Escrow).where(Escrow.job_id.in_(ids))).all()  # type: ignore[attr-defined]
    }
    legs_by_id = _escrow_legs_by_job(session, ids)
    candidates: list[_ChangeCandidate] = []
    for job_id in ids:
        row = rows_by_id.get(job_id)
        if row is None:
            continue
        legs = legs_by_id.get(job_id) or _new_leg_acc()
        candidate = _change_candidate_for_job(session, job_id, row, legs, min_height, stats, unproven_baseline)
        if candidate is not None:
            candidates.append(candidate)
    return candidates, stats, next_watermark


def _change_candidate_for_job(
    session,
    job_id: str,
    row: Escrow,
    legs: dict,
    min_height: int,
    stats: dict[str, int],
    unproven_baseline: Collection[str] = (),
):
    # Same floor rule as the fee pass: ANY settlement leg below the
    # floor (a reused id's old era) poisons the derivation — skip.
    if legs["min_settlement_height"] is None:
        stats["no_legs"] += 1
        return None
    if legs["min_settlement_height"] < min_height:
        stats["skipped_floor"] += 1
        return None
    # Heal first: a sealed refund leg marks the row regardless of where
    # the submission came from. refunded_at stays unset — on a released
    # escrow it means "refunded instead of released" (route semantics).
    # The commit is explicit: session_scope is a plain autocommit=False
    # session, so without it the mark rolls back at scope exit and the
    # row is re-found (and re-counted) every tick (A6b).
    refund_total = sum(legs["refund_values"])
    if legs["refund_tx_hash"] and (row.refund_tx_hash != legs["refund_tx_hash"] or row.refunded_amount != refund_total):
        # The mark-sweeper's own heal only writes refunded_at and the
        # hash — a row it stamped keeps refunded_amount NULL and would
        # re-enter this scan every cycle forever. Amount must equal the
        # sealed sum before the row counts as marked.
        row.refunded_amount = refund_total
        row.refund_tx_hash = legs["refund_tx_hash"]
        session.add(row)
        session.commit()
        stats["marked"] += 1
        return None
    if legs["lock_units"] <= 0 or not legs["release_values"]:
        # No lock, or no sealed provider release: the row's released_at
        # claim has no chain truth behind it (a dead release mark, or a
        # foreign/mistyped settlement leg feeding min_settlement_height).
        # Owed change only exists once the provider was actually paid —
        # refunding ≈lock here would race the release re-drive (C19).
        stats["no_legs"] += 1
        return None
    # A7: owed = lock − billed − refunded, with billed proven by the
    # recompute (never by inversion and never by row columns alone).
    bps = row.energy_fee_basis_points if row.energy_fee_basis_points is not None else DEFAULT_FEE_BPS
    proof = recompute_release_proofs(
        legs["release_legs"],
        row.billed_legs,
        fee_bps=bps,
        protected=bool(row.protected),
        credit_units=row.energy_provider_credit_units,
        net_floor_units=row.energy_net_floor_units,
        lock_units=legs["lock_units"],
    )
    if proof is None:
        _count_unproven_defer(stats, job_id, unproven_baseline)
        return None
    billed_total = proof[0]
    owed = legs["lock_units"] - billed_total - sum(legs["refund_values"])
    if owed <= 0:
        stats["no_owed"] += 1
        return None
    custody = legs["lock_units"] - sum(legs["release_values"]) - sum(legs["refund_values"]) - legs["swept_units"]
    if owed > custody:
        # Owed exceeds what custody holds — the chain would refuse the
        # refund anyway, so never sign it; this shape means a leg is
        # missing or the row/legs disagree and needs eyes, not backoff.
        _count_unproven_defer(stats, job_id, unproven_baseline)
        return None
    return _ChangeCandidate(job_id, row.buyer, row.provider, owed, custody)


def _count_change_pass(stats: dict[str, int]) -> None:
    try:
        from ..metrics import escrow_change_pass_total

        # Heartbeat: one "tick" per executed pass run (see _count_fee_pass).
        escrow_change_pass_total.labels(result="tick").inc()
        for result, n in stats.items():
            if n:
                escrow_change_pass_total.labels(result=result).inc(n)
    # metrics must never break the pass
    except Exception as e:  # noqa: BLE001
        _logger.debug("change-pass metrics emit failed: %s", e)


# --------------------------------------------------------------------------
# Orphan tx-only lock refund pass (#2380)
#
# ``sw_job_*`` ESCROW_LOCKs are minted by the shop-window CLI flows before the
# provider call and deliberately carry no market/coordinator job row and no
# escrow row — the same set ``aitbc_escrow_open_tx_only_lock`` alerts on. A
# provider-call failure (or a killed session) strands the lock: nothing
# selects it, nothing settles it, and the 30-day contract expiry nothing
# invokes is the only other exit. The inline ``_refund_orphaned_escrow``
# (#1767) dies with the session that hit the failure.
#
# This pass refunds the full lock to the recorded buyer once the lock is
# older than the min age and still has no settlement leg and no escrow row.
# Scope is deliberately prefix-bound to ``sw_job``: arbitrary manual
# ``market escrow create`` ids are NOT auto-refunded — a user may intend to
# settle them later. The prefix is the class whose rows provably never exist.
#
# Pure decision layer like the other passes: all DB work goes through
# ``session``; custody/pending probes and submission live in the sweeper
# module. Flags: ESCROW_ORPHAN_REFUND_PASS_ENABLED arms it,
# ESCROW_ORPHAN_REFUND_PASS_DRY_RUN logs and counts without submitting.
# --------------------------------------------------------------------------

_ORPHAN_JOB_PREFIX = "sw_job"


def _orphan_refund_pass_enabled() -> bool:
    return os.getenv("ESCROW_ORPHAN_REFUND_PASS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _orphan_refund_pass_dry_run() -> bool:
    return os.getenv("ESCROW_ORPHAN_REFUND_PASS_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


class _OrphanRefundCandidate(NamedTuple):
    job_id: str
    buyer_address: str
    provider_address: str
    owed_units: int
    custody_units: int


def _orphan_lock_ids(session, after_job_id: str, limit: int, through_job_id: str | None = None) -> list[str]:
    """Distinct ``sw_job*`` job_ids with a sealed ESCROW_LOCK, job_id-ordered.

    Same ring mechanics as the other passes: ``after_job_id`` bounds the
    window, ``through_job_id`` caps the wrap-around refill so nothing is
    examined twice in one pass.
    """
    jid = Transaction.payload["job_id"].as_string()
    stmt = (
        select(jid)
        .where(Transaction.type == "ESCROW_LOCK")
        .where(jid.like(f"{_ORPHAN_JOB_PREFIX}%"))
        .where(Transaction.status == "confirmed")
        .where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]
    )
    if after_job_id:
        stmt = stmt.where(jid > after_job_id)
    if through_job_id is not None:
        stmt = stmt.where(jid <= through_job_id)
    stmt = stmt.distinct().order_by(jid).limit(limit)
    return [str(j) for j in session.exec(stmt) if j]


def orphan_refund_candidates(
    session,
    now: datetime,
    *,
    max_jobs: int,
    min_age_seconds: int,
    min_height: int,
    after_job_id: str = "",
) -> tuple[list[_OrphanRefundCandidate], dict[str, int], str]:
    """Pick orphan tx-only locks eligible for a full buyer refund.

    A job qualifies only when its single sealed ESCROW_LOCK is at or above
    ``min_height`` (the v3-custody floor — below it a refund debits the
    settlement authority's own float, not custody), older than
    ``min_age_seconds``, and has no sealed ESCROW_RELEASE/ESCROW_REFUND leg
    and no escrow row. Multiple locks on one job_id are ambiguous — skip.
    Returns (candidates, stats, next_watermark).
    """
    stats = {
        "no_lock": 0,
        "multi_lock": 0,
        "settled": 0,
        "has_row": 0,
        "skipped_floor": 0,
        "deferred_age": 0,
    }
    wanted = _orphan_lock_ids(session, after_job_id, max_jobs)
    if len(wanted) < max_jobs and after_job_id:
        wanted += _orphan_lock_ids(session, "", max_jobs - len(wanted), through_job_id=after_job_id)
    next_watermark = wanted[-1] if wanted else ""
    if not wanted:
        return [], stats, next_watermark
    wanted_set = set(wanted)

    # One type-indexed scan for every escrow tx naming a candidate job —
    # same shape as _escrow_legs_by_job, matched in memory.
    jid = Transaction.payload["job_id"].as_string()
    locks: dict[str, list[Transaction]] = {}
    settled: set[str] = set()
    for tx in session.exec(
        _where_tx_confirmed(
            select(Transaction).where(
                Transaction.type.in_(("ESCROW_LOCK", "ESCROW_RELEASE", "ESCROW_REFUND")),  # type: ignore[attr-defined]
                jid.in_(wanted_set),
            )
        )
    ):
        job_id = (tx.payload or {}).get("job_id")
        if job_id not in wanted_set:
            continue
        if tx.type == "ESCROW_LOCK":
            locks.setdefault(job_id, []).append(tx)
        else:
            settled.add(job_id)

    row_ids = {
        r
        for r in session.exec(select(Escrow.job_id).where(Escrow.job_id.in_(wanted_set)))  # type: ignore[attr-defined]
        if isinstance(r, str)
    }

    candidates: list[_OrphanRefundCandidate] = []
    for job_id in wanted:
        candidate = _orphan_candidate_for_job(
            job_id, locks.get(job_id) or [], settled, row_ids, now, min_age_seconds, min_height, stats
        )
        if candidate is not None:
            candidates.append(candidate)
    return candidates, stats, next_watermark


def _orphan_candidate_for_job(
    job_id: str,
    job_locks: list[Transaction],
    settled: set[str],
    row_ids: set[str],
    now: datetime,
    min_age_seconds: int,
    min_height: int,
    stats: dict[str, int],
) -> _OrphanRefundCandidate | None:
    if job_id in settled:
        stats["settled"] += 1
        return None
    if job_id in row_ids:
        stats["has_row"] += 1
        return None
    if not job_locks:
        stats["no_lock"] += 1
        return None
    if len(job_locks) > 1:
        # A reused id with two locks has ambiguous custody — never
        # auto-refund; the tx-only alert keeps it visible for a human.
        stats["multi_lock"] += 1
        return None
    lock = job_locks[0]
    height = lock.block_height
    if height is None or height < min_height:
        stats["skipped_floor"] += 1
        return None
    at = lock.created_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if at is None or (now - at).total_seconds() < min_age_seconds:
        stats["deferred_age"] += 1
        return None
    provider = (lock.payload or {}).get("provider")
    owed = int(lock.value or 0)
    return _OrphanRefundCandidate(
        job_id=job_id,
        buyer_address=lock.sender,
        provider_address=provider if isinstance(provider, str) else "",
        owed_units=owed,
        custody_units=owed,
    )


def _count_orphan_refund_pass(stats: dict[str, int]) -> None:
    try:
        from ..metrics import escrow_orphan_refund_pass_total

        # Heartbeat: one "tick" per executed pass run (see _count_fee_pass).
        escrow_orphan_refund_pass_total.labels(result="tick").inc()
        for result, n in stats.items():
            if n:
                escrow_orphan_refund_pass_total.labels(result=result).inc(n)
    # metrics must never break the pass
    except Exception as e:  # noqa: BLE001
        _logger.debug("orphan-refund-pass metrics emit failed: %s", e)


# --------------------------------------------------------------------------
# Phantom-lock void pass (#2390)
#
# ``create_escrow`` persists the Escrow row with ``status="locked"`` and the
# submitted ``lock_tx_hash`` once ``_verify_funding_lock`` sees the lock —
# a *sealed* row or a *mempool* entry both qualify. A mempool-admitted lock
# can still be evicted (or lost with the mempool) before it seals: the row
# then reads locked/funded forever while ``_ensure_lock_sealed`` 425s every
# settlement attempt on a hash that never lands (live case:
# sw_job_20261120133522_2a4a4675, 21 Nov — #2386).
#
# This pass voids rows whose recorded ``lock_tx_hash`` resolves nowhere:
# not in the sealed ``transaction`` table and not in the proposer mempool,
# past a min age. ``status="void"`` is bookkeeping for "no funds ever moved";
# positive confirmed-lock proof reverses it, since then funds did move. The
# in-memory contract is evicted by the caller so ``GET /escrow`` stops
# reporting funded.
#
# Pure decision layer like the other passes: all DB work goes through
# ``session``; the sealed/mempool probes and the write live in the sweeper
# module. Flags: ESCROW_PHANTOM_VOID_PASS_ENABLED arms it,
# ESCROW_PHANTOM_VOID_PASS_DRY_RUN logs and counts without writing.
# --------------------------------------------------------------------------


def _phantom_void_pass_enabled() -> bool:
    return os.getenv("ESCROW_PHANTOM_VOID_PASS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _phantom_void_pass_dry_run() -> bool:
    return os.getenv("ESCROW_PHANTOM_VOID_PASS_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


class _PhantomVoidCandidate(NamedTuple):
    job_id: str
    lock_tx_hash: str
    chain_id: str
    created_at: datetime | None
    buyer: str
    provider: str
    amount_units: int
    protected: bool
    energy_quote_id: str | None
    energy_quote_digest: str | None
    energy_settlement_route: str | None
    energy_settlement_asset: str | None
    energy_settlement_unit_scale: int | None


def phantom_void_candidates(
    session,
    now: datetime,
    *,
    min_age_seconds: int,
    max_rows: int,
) -> list[_PhantomVoidCandidate]:
    """Escrow rows still claiming ``locked`` past the min age with a recorded
    lock hash and no settlement leg — the phantom-candidate set. Whether the
    hash is actually dead is decided per candidate by the sealed/mempool
    probes in the sweeper module."""
    cutoff = now.timestamp() - min_age_seconds
    # #5064: a row whose recorded lock hash is itself confirmed is alive and
    # awaiting settlement — the pass has nothing to do for it, yet uncapped
    # scanning kept it in the oldest-N window forever and starved every
    # newer actionable row. The scan selects only rows the pass can act on:
    # dead-lock rows the void half exists for, and rows sealed under another
    # hash that the repair half rewrites. Both fail the anti-join below.
    recorded_lock_sealed = (
        select(Transaction.tx_hash)
        .where(Transaction.tx_hash == Escrow.lock_tx_hash)
        .where(Transaction.chain_id == Escrow.chain_id)
        .where(Transaction.status == "confirmed")
        .where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]
    )
    stmt = (
        select(Escrow)
        .where(Escrow.status == "locked")
        .where(Escrow.lock_tx_hash.is_not(None))  # type: ignore[union-attr]
        .where(Escrow.released_at.is_(None))  # type: ignore[union-attr]
        .where(Escrow.refunded_at.is_(None))  # type: ignore[union-attr]
        .where(col(Escrow.created_at) < datetime.fromtimestamp(cutoff, UTC))
        .where(~recorded_lock_sealed.exists())
        .order_by(col(Escrow.created_at))
        .limit(max_rows)
    )
    return [
        _PhantomVoidCandidate(
            job_id=str(row.job_id),
            lock_tx_hash=str(row.lock_tx_hash),
            chain_id=str(row.chain_id),
            created_at=row.created_at,
            buyer=str(row.buyer),
            provider=str(row.provider),
            amount_units=int(row.amount or 0),
            protected=bool(row.protected),
            energy_quote_id=row.energy_quote_id,
            energy_quote_digest=row.energy_quote_digest,
            energy_settlement_route=row.energy_settlement_route,
            energy_settlement_asset=row.energy_settlement_asset,
            energy_settlement_unit_scale=row.energy_settlement_unit_scale,
        )
        for row in session.exec(stmt)
        if row.lock_tx_hash
    ]


def void_escrow_candidates(session, *, max_rows: int) -> list[_PhantomVoidCandidate]:
    """Void rows that may still be revived by a late-sealed lock.

    No age gate applies here: ``void`` means "no funds moved", so a positive
    confirmed-lock proof must repair the row as soon as the node can see it.
    The same bounded row shape as the phantom candidates keeps the write-side
    re-check simple.
    """
    # #5064: revival requires positive confirmed-lock proof carrying this
    # row's binding on its own chain — a void row with no such lock can
    # never revive, yet uncapped scanning kept the oldest 50 dead rows in
    # the window forever and starved every newer revivable row. The SQL
    # pre-filter is deliberately loose (chain + payload job_id only): the
    # exact buyer/provider/amount/energy binding stays with the per-
    # candidate Python proof, so the filter is a strict superset of
    # revivability and can never hide a revivable row — it only drops the
    # rows that provably have nothing to revive with.
    confirmed_lock_for_row = (
        _where_money_sealed(select(Transaction.tx_hash).where(Transaction.type == "ESCROW_LOCK"))
        .where(Transaction.chain_id == Escrow.chain_id)
        .where(Transaction.payload["job_id"].as_string() == Escrow.job_id)
    )
    stmt = (
        select(Escrow)
        .where(Escrow.status == "void")
        .where(Escrow.released_at.is_(None))  # type: ignore[union-attr]
        .where(Escrow.refunded_at.is_(None))  # type: ignore[union-attr]
        .where(confirmed_lock_for_row.exists())
        .order_by(col(Escrow.created_at))
        .limit(max_rows)
    )
    return [
        _PhantomVoidCandidate(
            job_id=str(row.job_id),
            lock_tx_hash=str(row.lock_tx_hash or ""),
            chain_id=str(row.chain_id),
            created_at=row.created_at,
            buyer=str(row.buyer),
            provider=str(row.provider),
            amount_units=int(row.amount or 0),
            protected=bool(row.protected),
            energy_quote_id=row.energy_quote_id,
            energy_quote_digest=row.energy_quote_digest,
            energy_settlement_route=row.energy_settlement_route,
            energy_settlement_asset=row.energy_settlement_asset,
            energy_settlement_unit_scale=row.energy_settlement_unit_scale,
        )
        for row in session.exec(stmt)
    ]


def _canonical_or_input(value: object) -> str:
    try:
        return canonical_address(str(value or ""))
    except (AttributeError, TypeError, ValueError):
        return str(value or "")


def confirmed_lock_hash_for_candidate(session, cand: _PhantomVoidCandidate, *, recipient: str) -> str | None:
    """The hash of a confirmed ESCROW_LOCK carrying exactly this row's binding.

    The void pass historically proved only the recorded envelope hash dead.
    That is the wrong question when a rebroadcast or a same-binding retry seals
    under another hash: the escrow's identity is job + buyer + provider +
    amount on its own chain. Anything less specific is not funding for this
    row and must never suppress the void or revive one. The recipient must be
    the escrow custody wallet as well: a same-payload transfer elsewhere moved
    value, but not into the custody account release/refund can spend.
    """
    stmt = (
        _where_money_sealed(select(Transaction).where(Transaction.type == "ESCROW_LOCK"))
        .where(Transaction.chain_id == cand.chain_id)
        .where(Transaction.payload["job_id"].as_string() == cand.job_id)
        .order_by(Transaction.id.desc())  # type: ignore[union-attr]
    )
    buyer = _canonical_or_input(cand.buyer)
    provider = _canonical_or_input(cand.provider)
    custody = _canonical_or_input(recipient)
    for tx in session.exec(stmt):
        payload = tx.payload if isinstance(tx.payload, dict) else {}
        if payload.get("action") != "escrow_lock" or payload.get("job_id") != cand.job_id:
            continue
        if _canonical_or_input(tx.sender) != buyer:
            continue
        if not custody or _canonical_or_input(tx.recipient) != custody:
            continue
        if _canonical_or_input(payload.get("provider")) != provider:
            continue
        if not energy_terms_match_row(
            payload,
            protected=cand.protected,
            energy_quote_id=cand.energy_quote_id,
            energy_quote_digest=cand.energy_quote_digest,
            settlement_route=cand.energy_settlement_route,
            settlement_asset=cand.energy_settlement_asset,
            settlement_unit_scale=cand.energy_settlement_unit_scale,
        ):
            continue
        try:
            if int(tx.value or 0) != cand.amount_units:
                continue
        except (TypeError, ValueError):
            continue
        return str(tx.tx_hash)
    return None


def _count_phantom_void_pass(stats: dict[str, int]) -> None:
    try:
        from ..metrics import escrow_phantom_void_pass_total

        # Heartbeat: one "tick" per executed pass run (see _count_fee_pass).
        escrow_phantom_void_pass_total.labels(result="tick").inc()
        for result, n in stats.items():
            if n:
                escrow_phantom_void_pass_total.labels(result=result).inc(n)
    # metrics must never break the pass
    except Exception as e:  # noqa: BLE001
        _logger.debug("phantom-void-pass metrics emit failed: %s", e)
