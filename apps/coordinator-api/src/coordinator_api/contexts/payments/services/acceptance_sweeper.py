"""Release escrow once a customer's acceptance window has expired (G3).

Holding a payment for review only works if something eventually ends the hold. A
customer who never comes back must not be able to keep a provider's earnings locked
by doing nothing, so this loop settles every held payment whose deadline has passed.

Unlike the settlement reconciler this is not opt-in. The reconciler re-drives
payouts that were supposed to have happened already, which is a decision an operator
makes per deployment; this one performs the release the acceptance window deferred.
Without it, enabling a window would simply stop paying providers.

It runs whenever a window is configured, and stands down when
COORDINATOR_ACCEPTANCE_WINDOW_SECONDS is 0, because nothing can enter the held state
then.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any
from collections.abc import Callable
from decimal import InvalidOperation

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError
from aitbc_shared import JobPayment

from ....storage.db import get_engine
from ...infrastructure.domain.job import Job
from ..acceptance import (
    DISPUTED,
    PENDING_ACCEPTANCE,
    deadline_from,
    deadline_passed,
    default_window_seconds,
    opened_window,
    window_seconds_for,
)

logger = get_logger(__name__)

# Expected failure surface for the acceptance sweep -- it calls
# PaymentService.release_payment, a money path, so the tuple mirrors the
# payment service's own surface: filesystem/JSON, data-shape, runtime,
# SQLAlchemy session errors, lazy imports, httpx transport errors, the
# aitbc error hierarchy, HTTPException (ownership/validation failures the
# service raises), decimal parse failures, timestamp overflows and
# assertion guards. BaseExceptions still propagate
# (asyncio.CancelledError is re-raised explicitly).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    RuntimeError,
    AssertionError,
    OverflowError,
    ImportError,
    SQLAlchemyError,
    AITBCError,
    httpx.HTTPError,
    InvalidOperation,
    HTTPException,
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def sweeper_enabled() -> bool:
    """Whether the sweeper should run: only when an acceptance window is configured."""
    if os.getenv("COORDINATOR_ACCEPTANCE_SWEEP_ENABLED", "true").strip().lower() not in ("1", "true", "yes", "on"):
        return False
    return default_window_seconds() > 0


class AcceptanceSweeper:
    """Settle held payments whose acceptance window has run out."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_ACCEPTANCE_SWEEP_INTERVAL_SECONDS", 60)
        self.batch_size = batch_size or _env_int("COORDINATOR_ACCEPTANCE_SWEEP_BATCH_SIZE", 50)
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _find_held(self, session: Any) -> list[Job]:
        """Jobs whose payment is waiting on the customer.

        Disputed payments are deliberately excluded: a rejection is a request for an
        operator to rule, and sweeping it to the provider on a timer would make the
        dispute path decorative.
        """
        stmt = (
            select(Job)
            .join(JobPayment, Job.payment_id == JobPayment.id)  # type: ignore[arg-type]
            .where(JobPayment.status == PENDING_ACCEPTANCE)
        )
        # Page with OFFSET until a short page: eligibility (deadline_passed)
        # is evaluated in Python, so a single LIMIT batch lets a head of
        # not-yet-eligible rows starve the expired ones behind them (#2699).
        out: list[Job] = []
        offset = 0
        while True:
            page = list(session.execute(stmt.order_by(JobPayment.id).offset(offset).limit(self.batch_size)).scalars().all())
            out.extend(page)
            if len(page) < self.batch_size:
                return out
            offset += self.batch_size

    async def _finish_refund_decision(self, session: Any, job: Job, payment: Any, decision: dict[str, Any]) -> str:
        """Re-drive a decided refund; returns the counts key for the outcome.

        True means the refund is recorded (settled or adopted); the
        RefundInflight sentinel and a definitive refusal both leave the row
        held — the money moving nowhere is the correct error side, and the
        next pass tries again."""
        from .payments import PaymentService
        from .payments_refund import RefundInflight

        try:
            refunded = await PaymentService(session).refund_payment(
                job.client_id,
                job.id,
                payment.id,
                str(decision.get("reason") or "refund decided"),
                is_admin=True,
            )
        except _OPS_ERRORS as e:
            logger.error("Acceptance sweep refund re-drive raised for job %s: %s", job.id, e)
            return "failed"
        if refunded is True:
            counts_note = "refunded"
        elif isinstance(refunded, RefundInflight):
            counts_note = "deferred"
        else:
            counts_note = "failed"
        if counts_note == "refunded":
            logger.info("Acceptance sweep finished the decided refund for job %s", job.id)
        else:
            logger.warning(
                "Acceptance sweep could not finish the decided refund for job %s (%s); retrying next sweep",
                job.id,
                counts_note,
            )
        return counts_note

    async def run_once(self) -> dict[str, int]:
        """One sweep. Returns counts for logging and tests."""
        from .payments import PaymentService

        counts = {"held": 0, "expired": 0, "released": 0, "failed": 0, "opened": 0, "refunded": 0, "deferred": 0}
        with self._session_factory() as session:
            for job in self._find_held(session):
                counts["held"] += 1
                if not job.payment_id:
                    continue
                payment = session.get(JobPayment, job.payment_id)
                if payment is None or payment.status == DISPUTED:
                    continue
                if not deadline_passed(payment.meta_data):
                    continue
                if deadline_from(payment.meta_data) is None:
                    # #5082: no deadline means the window never opened — upgraded
                    # legacy rows, lost metadata. Treating that as expired released
                    # the escrow on the very next sweep and the customer got no
                    # acceptance window at all: exactly the review pause the whole
                    # mechanism exists for, silently skipped. Open the window now
                    # instead — the customer gets the same pause every other
                    # customer gets and the provider is paid one window later.
                    payment.meta_data = opened_window(payment.meta_data, window_seconds_for(job.constraints))
                    payment.updated_at = datetime.now(UTC)
                    session.add(payment)
                    session.commit()  # ratchet: unawaited-async
                    counts["opened"] += 1
                    logger.info(
                        "Acceptance window never opened for job %s; opened it now instead of releasing payment %s",
                        job.id,
                        job.payment_id,
                    )
                    continue
                counts["expired"] += 1
                # #5160: a stored refund decision owns the row — finish the
                # refund, never release. The decision was recorded before the
                # send, so a dropped leg or a crash mid-answer leaves exactly
                # this evidence; the re-drive is idempotent (chain-dedup
                # adopts a late seal, a dropped leg is re-sent) and carries
                # admin authority because the decision did.
                decision = (payment.meta_data or {}).get("refund_decision")
                if isinstance(decision, dict):
                    counts[await self._finish_refund_decision(session, job, payment, decision)] += 1
                    continue
                try:
                    released = await PaymentService(session).release_payment(
                        job.client_id, job.id, job.payment_id, reason="Acceptance window expired"
                    )
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Acceptance sweep raised for job %s: %s", job.id, e)
                    continue
                if released:
                    job.payment_status = "released"
                    session.add(job)
                    # sync Session (sqlmodel)
                    session.commit()  # ratchet: unawaited-async
                    counts["released"] += 1
                    logger.info("Acceptance window expired for job %s; released payment %s", job.id, job.payment_id)
                else:
                    # Left held rather than marked released: the escrow is still funded,
                    # and the next sweep retries it.
                    counts["failed"] += 1
                    logger.warning("Job %s did not settle after its acceptance window; retrying next sweep", job.id)
        logger.debug(
            "Acceptance sweep complete: held=%s expired=%s released=%s failed=%s",
            counts["held"],
            counts["expired"],
            counts["released"],
            counts["failed"],
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Acceptance window sweeper started: window=%ss interval=%ss batch=%s",
            default_window_seconds(),
            self.interval_seconds,
            self.batch_size,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Acceptance sweep failed: %s", e)
                continue
            if counts["expired"]:
                logger.info(
                    "Acceptance sweep: expired=%s released=%s failed=%s",
                    counts["expired"],
                    counts["released"],
                    counts["failed"],
                )
