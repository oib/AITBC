"""Escrow-release helpers for the tasks router — extracted under the
module-size ratchet (tasks.py crossed the 2000-line ceiling when #3395/#3399
landed). Behavior-identical move; no logic changed.
"""

from __future__ import annotations

from typing import Any


def _record_reinvest_outcome(escrow_mgr: Any, entry: Any, submitter: Any) -> None:
    """Copy the chain's reinvest result onto the escrow entry, then persist it.

    The chain reports what it staked in the release response, which the
    submitter keeps on ``last_response``. Writing it to ``entry.metadata`` is
    what lets the escrow/task views show the outcome after the fact -- the
    entry is the durable record the status endpoints read.
    """
    if submitter is None:
        return
    last = submitter.last_response
    reinvest_stake_id = last.get("reinvest_stake_id")
    reinvest_amount = last.get("reinvest_amount")
    if not (reinvest_stake_id or reinvest_amount):
        return
    if reinvest_stake_id:
        entry.metadata["reinvest_stake_id"] = str(reinvest_stake_id)
    if reinvest_amount:
        entry.metadata["reinvest_amount"] = str(reinvest_amount)
    entry.metadata["reinvest_status"] = "staked" if reinvest_stake_id else "scheduled"
    escrow_mgr.persist_entry(entry)


def _release_submitter(entry: Any, task_id: str, job_tx_hash: str | None, amount_units: int | None, escrow_rpc: Any) -> Any:
    """On-chain release submitter for ``entry``; None for bookkeeping-only escrows.

    P2.4/GAP-43: a submission may have asked for a share of the release to be
    auto-staked for the provider; the chain derives the stake address from the
    escrow contract, so forwarding the percentage is all this side has to do.
    The float() conversion lives here so a corrupt stored percentage surfaces
    as ValueError inside the caller's try — a 409, not an unhandled 500 (#3399).
    """
    if not (escrow_rpc and entry.tx_hash_lock):
        return None
    from ..services.chain_escrow import make_release_submitter

    auto_reinvest_pct = entry.metadata.get("auto_reinvest_pct")
    return make_release_submitter(
        escrow_rpc,
        task_id,
        job_tx_hash=job_tx_hash,
        amount_units=amount_units,
        auto_reinvest_pct=float(auto_reinvest_pct) if auto_reinvest_pct is not None else None,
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
