"""Escrow-release helpers for the tasks router — extracted under the
module-size ratchet (tasks.py crossed the 2000-line ceiling when #3395/#3399
landed). Behavior-identical move; no logic changed.
"""

from __future__ import annotations

from typing import Any

from .. import state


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


def _release_submitter(entry: Any, task_id: str, job_tx_hash: str | None, amount_units: int | None) -> Any:
    """On-chain release submitter for ``entry``; None for bookkeeping-only escrows.

    P2.4/GAP-43: a submission may have asked for a share of the release to be
    auto-staked for the provider; the chain derives the stake address from the
    escrow contract, so forwarding the percentage is all this side has to do.
    The float() conversion lives here so a corrupt stored percentage surfaces
    as ValueError inside the caller's try — a 409, not an unhandled 500 (#3399).
    """
    if not (state.escrow_rpc and entry.tx_hash_lock):
        return None
    from ..services.chain_escrow import make_release_submitter

    auto_reinvest_pct = entry.metadata.get("auto_reinvest_pct")
    return make_release_submitter(
        state.escrow_rpc,
        task_id,
        job_tx_hash=job_tx_hash,
        amount_units=amount_units,
        auto_reinvest_pct=float(auto_reinvest_pct) if auto_reinvest_pct is not None else None,
        entry=entry,
    )
