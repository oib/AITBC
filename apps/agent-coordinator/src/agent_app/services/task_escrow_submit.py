"""Lookup-or-create for task payment escrows (#3396).

``PaymentEscrow.get_escrow_for_task`` and ``create_escrow`` each take the
manager lock separately, so two concurrent submits for one ``task_id``
could both observe "no escrow" and mint duplicate LOCKED rows on the same
on-chain escrow. ``escrow_for_task_submit`` runs the whole
check-then-create under one module-level lock; the durable partial unique
index on ``task_escrows(task_id)`` for active statuses (created in
``aitbc.db.agent_db.init_db``) is the cross-process backstop.
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import HTTPException

from aitbc.crypto.payment_escrow import EscrowStatus, PaymentEscrow

from ..models import TaskPayment

# Serializes the escrow lookup-or-create for task submissions. The critical
# section is dict + SQLite work only — the caller runs the chain lock RPC
# after this returns, outside the lock.
_TASK_ESCROW_CREATE_LOCK = threading.Lock()


def escrow_for_task_submit(
    payment_escrow: PaymentEscrow,
    payment: TaskPayment,
    task_id: str,
    chain_id: str,
    submitter: str | None,
) -> Any:
    """Look up or create the payment-escrow row for a task submission.

    ``payment_escrow`` is passed in (not read from ``state``) so tests and
    callers control the manager instance. Returns the live ``EscrowEntry``
    — the still-active escrow on a same-terms replay, or a fresh PENDING
    row. A terminal predecessor or mismatched payment terms raise before
    any row is minted.
    """
    with _TASK_ESCROW_CREATE_LOCK:
        # #1553: task_id is the caller-visible natural key — a retry after a lost
        # response must not mint a second escrow and POST a second on-chain lock.
        # Reuse the still-active escrow for this task; a terminal one refuses the
        # resubmission (#3382 — the chain escrow id is the task_id, so a fresh
        # row would collide with the settled chain record).
        existing = payment_escrow.get_escrow_for_task(task_id)
        if existing is not None and existing.status in (EscrowStatus.PENDING, EscrowStatus.LOCKED):
            # The replay is scoped to identical payment terms: task_id is
            # caller-chosen, so a different requester/agent/amount reusing it must
            # not inherit the first submission's escrow — that would let one
            # buyer's retry key hijack (or be hijacked by) another buyer's
            # payment. Mismatched terms are a conflict, not a replay.
            # #2864: timeout_seconds and auto_reinvest_pct are escrow terms too —
            # omitting them let a retry with different terms silently inherit the
            # first submission's escrow. Both are recorded on the entry metadata
            # at create time (auto_reinvest_pct already was; timeout_seconds is
            # new). Entries written before this fix lack the keys and compare as
            # None — a mismatched retry conflicts rather than replaying wrong
            # terms, which is the safe direction for a money path.
            same_terms = (
                existing.requester == payment.requester
                and existing.agent == payment.agent
                and existing.amount == payment.amount
                and existing.fee == payment.fee
                and existing.chain_id == chain_id
                and existing.metadata.get("timeout_seconds") == str(payment.timeout_seconds)
                and existing.metadata.get("auto_reinvest_pct")
                == (str(payment.auto_reinvest_pct) if payment.auto_reinvest_pct is not None else None)
            )
            if not same_terms:
                raise ValueError(f"task_id {task_id} already has an active escrow with different payment terms")
            escrow = existing
            # #3389: task_data is caller-controlled, so neither a first submit nor
            # a replay may copy payload_ref onto the escrow row. The payload proxy
            # reads the buyer-signed sealed lock instead.
            # #3005: a reused PENDING entry that reaches the chain lock must
            # prove the durable row first — the same contract the new-entry
            # path enforces below. A first submit whose strict write failed
            # leaves a poisoned in-memory PENDING; without this check a retry
            # would seal a funded escrow with no payment row — the orphan
            # failure #2998 exists to prevent.
            if escrow.status == EscrowStatus.PENDING:
                payment_escrow.persist_entry(escrow, strict=True)
        elif existing is not None:
            # #3382: the newest row for this task_id is terminal — the chain
            # escrow id IS the task_id, so a "fresh" escrow would collide with
            # the settled chain record: create answers duplicate:true with the
            # OLD lock hash and the old attestation can "release" the new row
            # while no AIT moves. task_id is single-use per chain escrow —
            # resubmit under a new id.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"task_id {task_id} already had an escrow that reached "
                    f"'{existing.status.value}' — resubmission under the same id is refused; "
                    "submit with a new task_id"
                ),
            )
        else:
            escrow = payment_escrow.create_escrow(
                task_id=task_id,
                chain_id=chain_id,
                requester=payment.requester,
                agent=payment.agent,
                amount=payment.amount,
                fee=payment.fee,
                timeout=payment.timeout_seconds,
            )
            # #2864: record the full payment terms on the entry so the replay
            # check above can prove identical terms — timeout_seconds joins
            # auto_reinvest_pct here (P2.4/GAP-43: the release path reads
            # auto_reinvest_pct back off the entry and forwards it to the chain;
            # keep it on the entry so it survives a restart between submit and
            # complete — the store serialises metadata).
            escrow.metadata["timeout_seconds"] = str(payment.timeout_seconds)
            if payment.auto_reinvest_pct is not None:
                escrow.metadata["auto_reinvest_pct"] = str(payment.auto_reinvest_pct)
            # #3388: record the submitting principal so a same-terms replay can
            # be bound to the original submitter once the escrow is live.
            if submitter is not None:
                escrow.metadata["submitter"] = submitter
            # #2998: the durable row must exist BEFORE the chain lock is
            # submitted — a swallowed store failure here is how a funded escrow
            # ends up with no payment row at all. Strict: a write failure aborts
            # the submit before any on-chain side effect.
            payment_escrow.persist_entry(escrow, strict=True)
    return escrow
