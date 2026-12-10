"""Terminal-mark displaced ``job_payments`` siblings (B6 cli-gap).

A job may accumulate several ``job_payments`` rows from retried funding attempts
while ``job.payment_id`` points at the canonical row. When that canonical payment
and the on-chain escrow are already terminal, stale siblings still showing
``escrowed`` or other active statuses pollute audits. This module marks them as
bookkeeping-only: status moves to ``failed`` when still held/active, with
``meta_data.displaced_sibling`` pointing at the canonical payment id.

Never mutates the row referenced by ``job.payment_id`` and never touches chain state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from collections.abc import Callable

from sqlalchemy import func
from sqlmodel import Session, col, select

from aitbc_shared import JobPayment

from ...infrastructure.domain.job import Job
from ..acceptance import DISPUTED, PENDING_ACCEPTANCE, SETTLEMENT_FAILED
from .payments_helpers import _escrow_record_is_settled

# Canonical coordinator payment statuses that mean "this pointer is done".
_CANONICAL_TERMINAL = frozenset({"released", "refunded"})

# Active-looking orphan statuses we downgrade to ``failed``.
_ORPHAN_ACTIVE_STATUSES = frozenset(
    {
        "pending",
        "escrowed",
        "confirmed",
        PENDING_ACCEPTANCE,
        DISPUTED,
        SETTLEMENT_FAILED,
    }
)

META_DISPLACED = "displaced_sibling"
META_SUPERSEDED_BY = "superseded_by"
META_ORPHAN_MARKED_AT = "orphan_marked_at"


@dataclass
class OrphanPaymentAction:
    job_id: str
    payment_id: str
    old_status: str
    new_status: str
    reason: str
    canonical_payment_id: str
    chain_state: str | None = None


@dataclass
class OrphanPaymentPruneResult:
    scanned_jobs: int = 0
    actions: list[OrphanPaymentAction] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    dry_run: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "scanned_jobs": self.scanned_jobs,
            "would_mark" if self.dry_run else "marked": len(self.actions),
            "actions": [
                {
                    "job_id": a.job_id,
                    "payment_id": a.payment_id,
                    "old_status": a.old_status,
                    "new_status": a.new_status,
                    "canonical_payment_id": a.canonical_payment_id,
                    "chain_state": a.chain_state,
                    "reason": a.reason,
                }
                for a in self.actions
            ],
            "skipped": self.skipped,
        }


def chain_escrow_is_terminal(record: dict[str, Any] | None) -> bool:
    """True when chain escrow is settled or void (SD-1 bookkeeping terminal)."""
    if not record:
        return False
    if _escrow_record_is_settled(record):
        return True
    state = str(record.get("state") or record.get("status") or "").lower()
    return state == "void"


def canonical_payment_is_terminal(payment: JobPayment, chain: dict[str, Any] | None) -> bool:
    if payment.status in _CANONICAL_TERMINAL:
        return True
    if payment.status == SETTLEMENT_FAILED and chain_escrow_is_terminal(chain):
        return True
    return False


def _chain_state_label(record: dict[str, Any] | None) -> str | None:
    if not record:
        return None
    return str(record.get("state") or record.get("status") or "").lower() or None


class OrphanPaymentPruner:
    """Find and mark displaced ``job_payments`` rows for one or many jobs."""

    def __init__(
        self,
        session: Session,
        *,
        escrow_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.session = session
        self._escrow_lookup = escrow_lookup

    def _escrow_for(self, job_id: str) -> dict[str, Any] | None:
        if self._escrow_lookup is None:
            return None
        return self._escrow_lookup(job_id)

    def _job_ids_with_multiple_payments(self, limit: int) -> list[str]:
        stmt = (
            select(JobPayment.job_id).group_by(col(JobPayment.job_id)).having(func.count(col(JobPayment.id)) > 1).limit(limit)
        )
        return list(self.session.execute(stmt).scalars().all())

    def prune(
        self,
        *,
        job_ids: list[str] | None = None,
        scan_all: bool = False,
        limit: int = 100,
        dry_run: bool = True,
        marked_by: str | None = None,
    ) -> OrphanPaymentPruneResult:
        if job_ids and scan_all:
            raise ValueError("pass job_ids or scan_all, not both")
        targets: list[str]
        if job_ids:
            targets = list(dict.fromkeys(job_ids))
        elif scan_all:
            targets = self._job_ids_with_multiple_payments(limit)
        else:
            raise ValueError("job_ids required unless scan_all is set")

        result = OrphanPaymentPruneResult(scanned_jobs=len(targets), dry_run=dry_run)
        for job_id in targets:
            self._prune_one_job(job_id, result, dry_run=dry_run, marked_by=marked_by)
        if not dry_run and result.actions:
            self.session.commit()
        return result

    def _prune_one_job(
        self,
        job_id: str,
        result: OrphanPaymentPruneResult,
        *,
        dry_run: bool,
        marked_by: str | None,
    ) -> None:
        job = self.session.get(Job, job_id)
        if not job or not job.payment_id:
            result.skipped.append({"job_id": job_id, "reason": "no_job_or_canonical_payment"})
            return

        canonical = self.session.get(JobPayment, job.payment_id)
        if not canonical:
            result.skipped.append({"job_id": job_id, "reason": "canonical_payment_missing"})
            return

        chain = self._escrow_for(job_id)
        if self._escrow_lookup is not None and not chain_escrow_is_terminal(chain):
            result.skipped.append(
                {
                    "job_id": job_id,
                    "reason": "chain_escrow_not_terminal",
                    "chain_state": _chain_state_label(chain),
                }
            )
            return

        if not canonical_payment_is_terminal(canonical, chain):
            result.skipped.append(
                {
                    "job_id": job_id,
                    "reason": "canonical_payment_not_terminal",
                    "canonical_status": canonical.status,
                }
            )
            return

        siblings = list(self.session.execute(select(JobPayment).where(JobPayment.job_id == job_id)).scalars().all())
        for payment in siblings:
            if payment.id == job.payment_id:
                continue
            action = self._plan_orphan_action(job_id, payment, canonical, chain)
            if action is None:
                continue
            result.actions.append(action)
            if not dry_run:
                self._apply_action(payment, action, marked_by=marked_by)
                self.session.add(payment)

    def _plan_orphan_action(
        self,
        job_id: str,
        payment: JobPayment,
        canonical: JobPayment,
        chain: dict[str, Any] | None,
    ) -> OrphanPaymentAction | None:
        meta = dict(payment.meta_data or {})
        if meta.get(META_DISPLACED) and meta.get(META_SUPERSEDED_BY) == canonical.id:
            return None

        if payment.status in _ORPHAN_ACTIVE_STATUSES:
            new_status = "failed"
            reason = "displaced_sibling_marked_failed"
        elif payment.status == "failed":
            new_status = "failed"
            reason = "displaced_sibling_meta_only"
        elif payment.status in _CANONICAL_TERMINAL:
            return None
        else:
            new_status = "failed"
            reason = "displaced_sibling_marked_failed"

        return OrphanPaymentAction(
            job_id=job_id,
            payment_id=payment.id,
            old_status=payment.status,
            new_status=new_status,
            reason=reason,
            canonical_payment_id=canonical.id,
            chain_state=_chain_state_label(chain),
        )

    def _apply_action(self, payment: JobPayment, action: OrphanPaymentAction, *, marked_by: str | None) -> None:
        meta = dict(payment.meta_data or {})
        meta[META_DISPLACED] = True
        meta[META_SUPERSEDED_BY] = action.canonical_payment_id
        meta[META_ORPHAN_MARKED_AT] = datetime.now(UTC).isoformat()
        if marked_by:
            meta["orphan_marked_by"] = marked_by
        payment.meta_data = meta
        if payment.status != action.new_status:
            payment.status = action.new_status
        payment.updated_at = datetime.now(UTC)
