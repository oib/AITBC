"""Escrow-release helpers for the tasks router — extracted under the
module-size ratchet (tasks.py crossed the 2000-line ceiling when #3395/#3399
landed). Behavior-identical move; no logic changed.
"""

from __future__ import annotations

import time
from typing import Any


def _release_submitter(entry: Any, task_id: str, job_tx_hash: str | None, amount_units: int | None, escrow_rpc: Any) -> Any:
    """On-chain release submitter for ``entry``; None for bookkeeping-only escrows."""
    if not (escrow_rpc and entry.tx_hash_lock):
        return None
    from ..services.chain_escrow import make_release_submitter

    return make_release_submitter(
        escrow_rpc,
        task_id,
        job_tx_hash=job_tx_hash,
        amount_units=amount_units,
        entry=entry,
    )


def _stamp_inflight_release(escrow_mgr: Any, entry: Any, exc: Any) -> None:
    """Record the chain-admitted in-flight release hash on the escrow row (#4506).

    The row itself stays LOCKED — this is dedup/reconciliation evidence for
    the chain-truth healers, not terminality. Best-effort like the other
    post-release bookkeeping: a persistence hiccup must never mask the 202.
    """
    import logging

    tx_hash = getattr(exc, "tx_hash", None)
    if not tx_hash:
        return
    entry.metadata["release_inflight_tx_hash"] = str(tx_hash)
    try:
        escrow_mgr.persist_entry(entry)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("inflight release-hash bookkeeping failed for %s", entry.escrow_id)


def _store_operator_release_decision(escrow_mgr: Any, entry: Any, body: Any, job_tx_hash: str | None) -> None:
    """Persist the operator's release adjudication BEFORE any chain send (#5103).

    Pre-fix the decision was written only after the release returned settled,
    so the 202 in-flight path — the usual case — and every send failure lost
    it: the expiry sweep then refunded the buyer against the operator's
    adjudication. The decision is durable the moment it is made; the sweep
    finishes it (``_operator_release_pass``). A failure here must stop the
    send — an unpersisted adjudication that goes on-chain recreates the
    exact hole this write closes, so the caller treats any raise as fatal
    for the request (nothing was sent; the operator retries).
    """
    # #5225: symmetric newest-wins — a release decided AFTER a stored refund
    # intent is the newer adjudication; the refund keys must not survive it
    # or both directions could drive the sweep.
    #
    # #5260: the entry object is SHARED with the manager's memory map, so
    # stamping keys before the persist proof diverges memory from disk on
    # exactly the failure the strict write exists to catch: the endpoint
    # answers "nothing was sent" while the sweep reads the live in-memory
    # intent and executes it anyway. Snapshot first; on any persist failure
    # the in-memory mutation rolls back with the disk write, so a failed
    # save means the decision has no effect — what the answer promises.
    prior_metadata = dict(entry.metadata)
    _clear_operator_refund_intent(entry)
    entry.metadata["operator_release_reason"] = body.reason
    entry.metadata["operator_release_at"] = time.time()
    if job_tx_hash:
        entry.metadata["attestation_job_tx_hash"] = job_tx_hash
    if body.amount_units is not None:
        entry.metadata["operator_release_amount_units"] = str(body.amount_units)
    # strict: the write IS the precondition (#5225 — the release side's
    # durability promise was previously unenforceable: persist_entry swallows
    # store failures unless strict, so a failed write still let the send go).
    try:
        escrow_mgr.persist_entry(entry, strict=True)
    except Exception:
        entry.metadata.clear()
        entry.metadata.update(prior_metadata)
        raise


def _store_operator_refund_decision(escrow_mgr: Any, entry: Any, reason: str) -> None:
    """Persist the operator's refund adjudication BEFORE any chain send (#5225).

    The exact mirror of #5103: pre-fix the refund decision reached the store
    only on a successful send, and the release clearing never reached it at
    all — a failed send plus a restart rehydrated the stale release intent
    and the sweep paid the provider against the operator's newest word. The
    write is atomic in one persist: refund keys stamped, release keys cleared.
    A failure here must stop the send — an unpersisted adjudication that goes
    on-chain recreates the exact hole this write closes, so the caller treats
    any raise as fatal for the request (nothing was sent; the operator retries).
    """
    # #5260: same shared-object divergence as the release side — snapshot
    # and roll back in memory when the strict persist fails, or the sweep
    # executes the decision the endpoint denied having sent.
    prior_metadata = dict(entry.metadata)
    _clear_operator_release_intent(entry)
    entry.metadata["operator_refund_reason"] = reason
    entry.metadata["operator_refund_at"] = time.time()
    try:
        escrow_mgr.persist_entry(entry, strict=True)
    except Exception:
        entry.metadata.clear()
        entry.metadata.update(prior_metadata)
        raise


def _clear_operator_refund_intent(entry: Any) -> None:
    """Drop the refund-intent keys when the operator's NEWEST adjudication is
    a release (#5225) — symmetric with the release clearing."""
    for key in ("operator_refund_reason", "operator_refund_at"):
        entry.metadata.pop(key, None)


def _clear_operator_release_intent(entry: Any) -> None:
    """Drop the release-intent keys when the operator's NEWEST adjudication
    is a refund (#5103) — the sweep drives the latest word, never a stale one."""
    for key in ("operator_release_reason", "operator_release_at", "operator_release_amount_units"):
        entry.metadata.pop(key, None)


async def _run_release_translated(escrow_mgr: Any, entry: Any, build_submitter: Any, *, log_context: str) -> Any:
    """Run ``mgr.release`` translating chain answers into HTTP semantics (#4506).

    Returns ``(entry, submitter)`` — the caller needs the submitter for the
    reinvest-outcome bookkeeping on ``last_response``. Shared by the provider
    /complete and operator admin-settle paths — extracted under the c901
    ratchet so the inflight translation does not pile yet more branches into
    the two largest router functions. Sequencing note: the inflight catch
    must precede the generic catch — admission is not failure.
    """
    import logging

    from fastapi import HTTPException

    from ..blocking import run_blocking
    from ..services.chain_escrow import EscrowReleaseInflight

    try:
        # #3399: the submitter construction itself can raise (corrupt stored
        # metadata) — it must happen inside this try so the ValueError catch
        # below surfaces it as a 409, not an unhandled 500.
        submitter = build_submitter()
        released = await run_blocking(escrow_mgr.release, entry.escrow_id, submitter=submitter)
        return released, submitter
    except EscrowReleaseInflight as e:
        # #4506: the chain admitted the release leg but has not sealed — the
        # row stays LOCKED; stamp the hash as dedup evidence and answer 202 so
        # the caller re-drives after seal instead of treating it as failure.
        await run_blocking(_stamp_inflight_release, escrow_mgr, entry, e)
        raise HTTPException(
            status_code=202,
            detail="On-chain escrow release admitted; settlement pending seal — retry to re-drive",
            headers={"Retry-After": "5"},
        ) from None
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception:
        logging.getLogger(__name__).exception("On-chain escrow release failed for %s", log_context)
        raise HTTPException(
            status_code=502,
            detail="On-chain escrow release failed; the payment was not released",
        ) from None
