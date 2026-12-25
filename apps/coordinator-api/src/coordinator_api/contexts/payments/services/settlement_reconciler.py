"""Retry escrow releases whose on-chain settlement never landed.

A job can complete, have its payment escrowed, and still fail to settle: the chain
RPC may be briefly unreachable, or the settlement key misconfigured. Since release
now reports an unsettled payout instead of claiming success, such a payment stays
`escrowed` -- correct, but nothing retries it, so the provider's earnings sit in
`pending` indefinitely.

Retrying is only safe because settlement is idempotent. The ESCROW_RELEASE
transaction is deterministic, so a duplicate submitted at the same nonce is
deduplicated by the mempool, and the chain-side lookup short-circuits a job that
already settled. Without those two properties this loop would risk paying twice.

Disabled by default; set ESCROW_RECONCILER_ENABLED=true to run it.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from collections.abc import Callable
from decimal import InvalidOperation

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError

from ....storage.db import get_engine
from ...infrastructure.domain.job import Job
from ..acceptance import (
    DISPUTED,
    PENDING_ACCEPTANCE,
    SETTLEMENT_FAILED,
    deadline_from,
    opened_window,
    window_seconds_for,
)
from aitbc_shared import JobPayment, PaymentEscrow

logger = get_logger(__name__)

# Expected failure surface for the settlement reconciler -- it calls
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


def reconciler_enabled() -> bool:
    """Whether the reconciler should run. Off unless explicitly enabled."""
    return os.getenv("ESCROW_RECONCILER_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


def _supersede_contradicted_ruling(meta: dict[str, Any], *, adopted: str) -> None:
    """Void-with-evidence a stored operator ruling the chain has contradicted (#5183).

    The ruling can no longer be fulfilled — the chain settled the other way —
    so the record must not keep presenting it as the live resolution. The
    slash obligation rides the refund's settlement by design (#5101): when the
    chain paid the provider instead, that settlement can never happen, and the
    obligation is voided rather than fulfilled — whether the fraud finding
    still deserves the burn is a deliberate operator decision, not a
    side-effect of a lost race.
    """
    ruling = meta.get("operator_ruling")
    if isinstance(ruling, dict) and ruling.get("outcome") and ruling.get("outcome") != adopted:
        meta["ruling_superseded"] = {
            "outcome": ruling.get("outcome"),
            "reason": ruling.get("reason"),
            "ruled_at": ruling.get("ruled_at"),
            "ruled_by": ruling.get("ruled_by"),
            "note": "the chain settled " + adopted + " underneath this ruling; it can never be fulfilled",
        }
        del meta["operator_ruling"]
    obligation = meta.get("slash_obligation")
    if adopted == "released" and isinstance(obligation, dict) and not obligation.get("fulfilled_at"):
        obligation["voided_at"] = datetime.now(UTC).isoformat()
        obligation["void_reason"] = (
            "the chain released the escrow to the provider; the refund this obligation follows can never settle"
        )


class SettlementReconciler:
    """Re-attempt escrow releases for completed jobs that never settled on-chain."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        min_age_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("ESCROW_RECONCILER_INTERVAL_SECONDS", 300)
        # Give the normal completion path time to settle before treating a job as stuck.
        self.min_age_seconds = min_age_seconds or _env_int("ESCROW_RECONCILER_MIN_AGE_SECONDS", 120)
        self.batch_size = batch_size or _env_int("ESCROW_RECONCILER_BATCH_SIZE", 25)
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _find_unsettled(self, session: Any) -> list[Job]:
        """Completed jobs whose payment is still escrowed past the grace period.

        The gate keys on ``status == 'escrowed'`` alone. It previously also
        required ``escrowed_at IS NOT NULL``, which let an inconsistently
        stamped row (status escrowed, timestamp never written — exactly the
        class that produced the hashless refund rows) escape the sweep forever.
        ``release_payment`` re-verifies on-chain state before doing anything,
        so widening the query is safe; being skipped silently is not.
        """
        # Job.completed_at is a naive-UTC column (SQLModel datetime maps to
        # DateTime without tz); bind a naive cutoff like the reapers do so
        # the comparison does not depend on dialect tz coercion (#1575).
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)
        stmt = (
            select(Job)
            .join(JobPayment, Job.payment_id == JobPayment.id)  # type: ignore[arg-type]
            .where(JobPayment.status == "escrowed")
            .where(Job.completed_at.is_not(None))  # type: ignore[union-attr]
            .where(Job.completed_at < cutoff)  # type: ignore[operator]
            .limit(self.batch_size)
        )
        return list(session.execute(stmt).scalars().all())

    def _audit_candidates(self, session: Any, stmt: Any, stamp_key: str) -> list[Any]:
        """Page ``stmt`` with OFFSET, collecting audit-due rows up to budget.

        #3013: the previous shape applied ``LIMIT`` *before* the Python-side
        ``_audit_due`` check, so a full head of recently-audited rows hid
        every older eligible row until the 30-day window excluded it. Paging
        until a short page — the sibling sweepers' pattern — while capping
        the number of *due* rows audited keeps RPC work bounded and the 20h
        stamp cadence intact, and guarantees forward progress: audited rows
        get stamped and leave the due set, so the queue advances every pass.
        """
        budget = self.batch_size * 10
        offset = 0
        due: list[Any] = []
        while len(due) < budget:
            page = list(session.execute(stmt.offset(offset).limit(budget)).scalars().all())
            if not page:
                break
            due.extend(p for p in page if self._audit_due(p, stamp_key))
            if len(page) < budget:
                break
            offset += budget
        return due[:budget]

    def _find_unsealed_release_hashes(self, session: Any) -> list[Any]:
        """Released payments whose recorded tx hash is old enough to have sealed.

        The release endpoint reports the hash of the envelope it *submitted*.
        A pending envelope that later dies (mempool eviction, nonce race) is
        replaced by a resubmission that seals under a different hash, leaving
        ``transaction_hash`` pointing at a transaction that never existed
        on-chain (#2483). This pass audits those rows against the chain.
        """
        newest = datetime.now(UTC) - timedelta(days=30)
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)
        stmt = (
            select(JobPayment)
            .where(JobPayment.status == "released")
            .where(JobPayment.transaction_hash.is_not(None))  # type: ignore[union-attr]
            .where(JobPayment.released_at.is_not(None))  # type: ignore[union-attr]
            .where(JobPayment.released_at < cutoff)  # type: ignore[operator]
            .where(JobPayment.released_at > newest.replace(tzinfo=None))  # type: ignore[operator]
            # Newest first: hash_ok rows stay eligible, so without an explicit
            # order the same head of the table would starve the tail (#2483).
            .order_by(JobPayment.released_at.desc())  # type: ignore[union-attr]
        )
        return self._audit_candidates(session, stmt, "release_hash_audit_at")

    @staticmethod
    async def _recorded_hash_state(
        client: httpx.AsyncClient, rpc: str, tx_hash: str, tx_type: str = "ESCROW_RELEASE"
    ) -> bool | None:
        """True when the recorded hash resolves to a *sealed* tx, False on a
        definitive non-sealed answer (404 or an apply-rejected row), None when
        unverifiable.

        #2516: ``GET /rpc/transaction/{hash}`` answers 200 for more than a
        sealed transaction — an apply-rejected row (``status="rejected"``,
        ``block_height=None``) and a mempool ``state="pending"`` view both
        return 200. Only ``status="confirmed"`` with a non-null
        ``block_height`` proves the envelope took effect; a ``rejected``
        body is a definitive miss (the adopt/critical branch must run), and
        anything else — pending views, unreadable bodies, unknown statuses —
        stays unverifiable so the row is retried, never stamped.
        """
        try:
            resp = await client.get(f"{rpc}/rpc/transaction/{tx_hash}")
        except httpx.HTTPError:
            return None
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("state") == "pending":
            return None
        if body.get("status") == "rejected":
            return False
        # A hash that sealed as some other transaction type is not the
        # recorded settlement leg either — definitive miss, let the audit adopt.
        body_type = body.get("type")
        if body_type is not None and body_type != tx_type:
            return False
        if body.get("status") == "confirmed" and body.get("block_height") is not None:
            return True
        return None

    @staticmethod
    async def _sealed_settlement_hashes(client: httpx.AsyncClient, rpc: str, job_id: str, tx_type: str) -> set[str] | None:
        """Confirmed ``tx_type`` hashes for a job; None when unverifiable."""
        try:
            resp = await client.get(
                f"{rpc}/rpc/transactions",
                params={"transaction_type": tx_type, "job_id": job_id, "limit": 20},
            )
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            rows = resp.json()
        except ValueError:
            return None
        # #3034: only a JSON list is a usable answer. A decodable non-list
        # body (an error object, ``{"transactions": [...]}``, ``null``)
        # iterates as an empty result and would read as *authoritative
        # absence* — the refund path would requeue on unusable evidence.
        # Unusable must stay unverifiable (None), never empty.
        if not isinstance(rows, list):
            return None
        return {
            str(row.get("transaction_hash") or row.get("tx_hash"))
            for row in rows
            if isinstance(row, dict)
            and row.get("status") == "confirmed"
            # #3034: same seal standard as #3016 — a "confirmed" row
            # without a block height never sealed and cannot establish
            # settlement or be adopted as the replacement hash.
            and row.get("block_height") is not None
            and (row.get("transaction_hash") or row.get("tx_hash"))
        }

    @staticmethod
    def _mark_audited(
        session: Any,
        payment: Any,
        stamp_key: str = "release_hash_audit_at",
        attempt_field: str | None = None,
        expected_hash: str | None = None,
    ) -> bool:
        """Stamp the audit time so the next pass skips this row for ~20h.

        #3038: when ``attempt_field``/``expected_hash`` are given the stamp
        is attempt-scoped. The chain reads ran against the hash snapshotted
        before the awaits — another worker may have persisted a *newer*
        attempt since, and an unscoped stamp would defer that attempt's own
        audit by ~20h while its ``meta_data`` write races the newer
        attempt's audit-trail keys. A mismatched row is left untouched.
        """
        if attempt_field is not None and expected_hash is not None:
            # sync Session (sqlmodel)
            session.refresh(payment)  # ratchet: unawaited-async
            if getattr(payment, attempt_field, None) != expected_hash:
                return False
        meta = dict(payment.meta_data or {})
        meta[stamp_key] = datetime.now(UTC).isoformat()
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        return True

    @staticmethod
    def _audit_due(payment: Any, stamp_key: str = "release_hash_audit_at") -> bool:
        meta = getattr(payment, "meta_data", None) or {}
        stamped = meta.get(stamp_key) if isinstance(meta, dict) else None
        if not stamped:
            return True
        try:
            return datetime.now(UTC) - datetime.fromisoformat(str(stamped)) > timedelta(hours=20)
        except ValueError:
            return True

    @staticmethod
    def _readopt_release_hash(session: Any, payment: Any, recorded: str, new_hash: str, counts: dict[str, int]) -> None:
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        # #3038: same attempt-CAS as the refund side (#3033) — adopting the
        # sealed replacement is only valid while the row still carries the
        # hash this audit actually probed. A newer attempt's hash is never
        # overwritten by stale evidence.
        if payment.status != "released" or payment.transaction_hash != recorded:
            return
        meta = dict(payment.meta_data or {})
        meta["release_tx_hash_corrected"] = {
            "from": recorded,
            "to": new_hash,
            "at": datetime.now(UTC).isoformat(),
        }
        meta["release_hash_audit_at"] = datetime.now(UTC).isoformat()
        payment.transaction_hash = new_hash
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts["hash_readopted"] += 1
        logger.warning(
            "Payment %s release hash corrected for job %s: %s -> %s (recorded envelope never sealed)",
            payment.id,
            payment.job_id,
            recorded,
            new_hash,
        )

    async def _audit_one_release_hash(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        counts: dict[str, int],
    ) -> None:
        recorded = payment.transaction_hash
        state = await self._recorded_hash_state(client, rpc, recorded)
        if state is None:
            counts["hash_unreachable"] += 1
        elif state:
            counts["hash_ok"] += 1
            self._mark_audited(session, payment, attempt_field="transaction_hash", expected_hash=recorded)
        else:
            await self._audit_missing_hash(client, rpc, session, payment, recorded, counts)

    async def _audit_missing_hash(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        recorded: str,
        counts: dict[str, int],
    ) -> None:
        sealed = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_RELEASE")
        if sealed is None:
            counts["hash_unreachable"] += 1
            return
        sealed.discard(recorded)
        if len(sealed) == 1:
            self._readopt_release_hash(session, payment, recorded, sealed.pop(), counts)
        elif not sealed:
            counts["hash_unbacked"] += 1
            self._mark_audited(session, payment, attempt_field="transaction_hash", expected_hash=recorded)
            logger.critical(
                "Payment %s is released but no sealed ESCROW_RELEASE exists for job %s "
                "(recorded hash %s never sealed) -- manual chain verification required",
                payment.id,
                payment.job_id,
                recorded,
            )
        else:
            counts["hash_ambiguous"] += 1
            self._mark_audited(session, payment, attempt_field="transaction_hash", expected_hash=recorded)
            logger.error(
                "Payment %s job %s has multiple sealed ESCROW_RELEASE hashes %s -- leaving recorded %s",
                payment.id,
                payment.job_id,
                sorted(sealed),
                recorded,
            )

    async def _audit_release_hashes(self) -> dict[str, int]:
        """Verify each released payment's recorded hash actually sealed.

        When the recorded envelope never sealed but exactly one confirmed
        ESCROW_RELEASE exists for the same job, adopt that hash — the payment
        *was* settled, only the recorded pointer was stale. A released payment
        with no sealed release behind it is logged critical: the audit never
        guesses a hash, and an unreachable chain leaves the row untouched.
        """
        counts = {"hash_ok": 0, "hash_readopted": 0, "hash_unbacked": 0, "hash_ambiguous": 0, "hash_unreachable": 0}
        with self._session_factory() as session:
            candidates = [p for p in self._find_unsealed_release_hashes(session) if getattr(p, "transaction_hash", None)]
            if not candidates:
                return counts
            from . import payments as _pm

            rpc = _pm.settings.blockchain_rpc_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                for payment in candidates:
                    if not self._audit_due(payment):
                        continue
                    await self._audit_one_release_hash(client, rpc, session, payment, counts)
        return counts

    # --- #5163: settlement_failed chain-truth adoption -------------------------
    #
    # A release that seals after the row already went terminal — the chain
    # standstill case being the audited one: past the 6h deferral bound the
    # attempt cap closes the row while the release still waits in the pool,
    # because the bound's reasoning (mempool TTL) does not hold when no
    # blocks are being produced at all. When blocks return the release seals
    # and the provider IS paid — the record must mirror that. The scan below
    # is deliberately cause-agnostic: whatever wrote settlement_failed (the
    # standstill, the S-10 hashless answer, an operator parking), exactly one
    # sealed ESCROW_RELEASE behind the row is proof the money moved, and the
    # row is adopted to released with that hash. Verifiable absence changes
    # nothing — the row correctly stays failed — and ambiguity is never
    # guessed.

    def _find_failed_settlements(self, session: Any) -> list[Any]:
        """Terminal-failed payments recent enough to still matter, audit-cadenced."""
        newest = datetime.now(UTC) - timedelta(days=30)
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)
        # updated_at is a non-nullable column, so unlike the released_at
        # scans no nullness clause is needed; mypy types the class attribute
        # as plain datetime, hence the attr-defined ignore on desc() only.
        stmt = (
            select(JobPayment)
            .where(JobPayment.status == SETTLEMENT_FAILED)
            .where(JobPayment.updated_at < cutoff)
            .where(JobPayment.updated_at > newest.replace(tzinfo=None))
            .order_by(JobPayment.updated_at.desc())  # type: ignore[attr-defined]
        )
        return self._audit_candidates(session, stmt, "sf_chain_audit_at")

    @staticmethod
    def _close_escrow_for_chain_closure(session: Any, payment: Any, *, released: bool, at: datetime) -> None:
        """#5272: closing a payment from the chain's own record closes its
        escrow entry in the same save — mirroring the normal release/refund
        paths exactly. Without it the row stays open here while the money has
        already moved on chain, and ``escrow_locked`` in the economy figures
        counts it as locked forever: the reconcile pass itself runs only over
        pending rows, so nothing ever repairs it."""
        escrow = session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment.id)).scalars().first()
        if escrow is None:
            return
        if released:
            escrow.is_released = True
            escrow.released_at = at
        else:
            escrow.is_refunded = True
            escrow.is_active = False
            escrow.refunded_at = at

    @staticmethod
    def _adopt_sealed_release(session: Any, payment: Any, new_hash: str, counts: dict[str, int]) -> None:
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        # Same discipline as the hash readoption (#3038): adopt only while
        # the row is still in the state this audit probed — a row settled or
        # refunded since the scan started keeps its own truth.
        if payment.status != SETTLEMENT_FAILED:
            return
        meta = dict(payment.meta_data or {})
        now_iso = datetime.now(UTC).isoformat()
        meta["settlement_failed_release_adopted"] = {
            "hash": new_hash,
            "at": now_iso,
            "note": "sealed ESCROW_RELEASE found behind a settlement_failed row — the provider was paid on chain; the record now mirrors it",
        }
        if payment.transaction_hash and payment.transaction_hash != new_hash:
            meta["settlement_failed_release_adopted"]["previous_hash"] = payment.transaction_hash
        meta["sf_chain_audit_at"] = now_iso
        payment.status = "released"
        payment.transaction_hash = new_hash
        payment.released_at = datetime.now(UTC)
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        job = session.get(Job, payment.job_id) if payment.job_id else None
        if job is not None and getattr(job, "payment_status", None) == SETTLEMENT_FAILED:
            job.payment_status = "released"
            session.add(job)
        SettlementReconciler._close_escrow_for_chain_closure(session, payment, released=True, at=payment.released_at)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts["sf_adopted_released"] += 1
        logger.warning(
            "Payment %s adopted to released for job %s: sealed ESCROW_RELEASE %s exists behind a settlement_failed row",
            payment.id,
            payment.job_id,
            new_hash,
        )

    async def _audit_one_failed_settlement(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        counts: dict[str, int],
    ) -> None:
        releases = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_RELEASE")
        refunds = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_REFUND")
        if releases is None or refunds is None:
            counts["sf_unreachable"] += 1
            return
        # #5183: the audit's fourth row — the release the row failed on never
        # sealed, but the refund that raced it did. Chain truth is the only
        # truth: exactly one direction sealed means that direction happened.
        if len(releases) == 1 and not refunds:
            self._adopt_sealed_release(session, payment, releases.pop(), counts)
        elif len(refunds) == 1 and not releases:
            self._adopt_sealed_refund(session, payment, refunds.pop(), counts, status_key="sf")
        elif not releases and not refunds:
            counts["sf_unreleased"] += 1
            self._mark_audited(session, payment, stamp_key="sf_chain_audit_at")
        else:
            counts["sf_ambiguous"] += 1
            self._mark_audited(session, payment, stamp_key="sf_chain_audit_at")
            logger.error(
                "Payment %s job %s is settlement_failed but the chain state is ambiguous (releases %s refunds %s) -- adopting neither",
                payment.id,
                payment.job_id,
                sorted(releases),
                sorted(refunds),
            )

    async def _audit_failed_settlements(self) -> dict[str, int]:
        """Adopt chain truth for terminal-failed rows: exactly one sealed
        ESCROW_RELEASE behind a settlement_failed row means the provider was
        paid — the row becomes released with that hash."""
        counts = {
            "sf_adopted_released": 0,
            "sf_adopted_refunded": 0,
            "sf_unreleased": 0,
            "sf_ambiguous": 0,
            "sf_unreachable": 0,
        }
        with self._session_factory() as session:
            # Same defensive shaping as the release-hash audit: only rows
            # carrying a job reference can be probed against the chain at
            # all (the query filters in production; the sweep harnesses
            # answer every query with the same list).
            candidates = [p for p in self._find_failed_settlements(session) if getattr(p, "job_id", None)]
            if not candidates:
                return counts
            from . import payments as _pm

            rpc = _pm.settings.blockchain_rpc_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                for payment in candidates:
                    if not self._audit_due(payment, stamp_key="sf_chain_audit_at"):
                        continue
                    await self._audit_one_failed_settlement(client, rpc, session, payment, counts)
        return counts

    @staticmethod
    def _adopt_sealed_refund(session: Any, payment: Any, new_hash: str, counts: dict[str, int], status_key: str) -> None:
        """Adopt the chain's sealed refund onto a row the record failed or disputed.

        ``status_key`` is ``sf`` (settlement_failed scan) or ``disp`` (disputed
        scan) — the count keys and evidence names follow it. Same CAS discipline
        as the release adoption: the row must still be in the probed state.
        """
        probed_status = SETTLEMENT_FAILED if status_key == "sf" else DISPUTED
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        if payment.status != probed_status:
            return
        meta = dict(payment.meta_data or {})
        now_iso = datetime.now(UTC).isoformat()
        meta[probed_status + "_refund_adopted"] = {
            "hash": new_hash,
            "at": now_iso,
            "note": f"sealed ESCROW_REFUND found behind a {probed_status} row — the buyer was repaid on chain; the record now mirrors it",
        }
        stamp_key = "sf_chain_audit_at" if status_key == "sf" else "disputed_chain_audit_at"
        meta[stamp_key] = now_iso
        _supersede_contradicted_ruling(meta, adopted="refunded")
        payment.status = "refunded"
        payment.refund_transaction_hash = new_hash
        payment.refunded_at = datetime.now(UTC)
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        job = session.get(Job, payment.job_id) if payment.job_id else None
        if job is not None and getattr(job, "payment_status", None) == probed_status:
            job.payment_status = "refunded"
            session.add(job)
        SettlementReconciler._close_escrow_for_chain_closure(session, payment, released=False, at=payment.refunded_at)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts[status_key + "_adopted_refunded"] += 1
        logger.warning(
            "Payment %s adopted to refunded for job %s: sealed ESCROW_REFUND %s exists behind a %s row",
            payment.id,
            payment.job_id,
            new_hash,
            probed_status,
        )

    # --- #5183: disputed-payment chain-truth audit ----------------------------
    #
    # A dispute or a ruling can be accepted while the opposite payment is in
    # flight — two decisions within one block time are inherent, the gates can
    # only shrink the window. This pass is the safety net the auditor asked
    # for: copy the chain's final escrow state onto ``disputed`` rows. Exactly
    # one sealed settlement decides the direction; ambiguity is never guessed.

    def _find_disputed_settlements(self, session: Any) -> list[Any]:
        """Disputed payments recent enough to still matter, audit-cadenced."""
        newest = datetime.now(UTC) - timedelta(days=30)
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)
        stmt = (
            select(JobPayment)
            .where(JobPayment.status == DISPUTED)
            .where(JobPayment.updated_at < cutoff)
            .where(JobPayment.updated_at > newest.replace(tzinfo=None))
            .order_by(JobPayment.updated_at.desc())  # type: ignore[attr-defined]
        )
        return self._audit_candidates(session, stmt, "disputed_chain_audit_at")

    @staticmethod
    def _adopt_disputed_release(session: Any, payment: Any, new_hash: str, counts: dict[str, int]) -> None:
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        if payment.status != DISPUTED:
            return
        meta = dict(payment.meta_data or {})
        now_iso = datetime.now(UTC).isoformat()
        meta["disputed_release_adopted"] = {
            "hash": new_hash,
            "at": now_iso,
            "note": "sealed ESCROW_RELEASE found behind a disputed row — the provider was paid on chain; the record now mirrors it",
        }
        meta["disputed_chain_audit_at"] = now_iso
        _supersede_contradicted_ruling(meta, adopted="released")
        payment.status = "released"
        payment.transaction_hash = new_hash
        payment.released_at = datetime.now(UTC)
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        job = session.get(Job, payment.job_id) if payment.job_id else None
        if job is not None and getattr(job, "payment_status", None) == DISPUTED:
            job.payment_status = "released"
            session.add(job)
        SettlementReconciler._close_escrow_for_chain_closure(session, payment, released=True, at=payment.released_at)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts["disp_adopted_released"] += 1
        logger.warning(
            "Payment %s adopted to released for job %s: sealed ESCROW_RELEASE %s exists behind a disputed row",
            payment.id,
            payment.job_id,
            new_hash,
        )

    async def _audit_one_disputed(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        counts: dict[str, int],
    ) -> None:
        releases = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_RELEASE")
        refunds = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_REFUND")
        if releases is None or refunds is None:
            counts["disp_unreachable"] += 1
            return
        if len(releases) == 1 and not refunds:
            self._adopt_disputed_release(session, payment, releases.pop(), counts)
        elif len(refunds) == 1 and not releases:
            self._adopt_sealed_refund(session, payment, refunds.pop(), counts, status_key="disp")
        elif not releases and not refunds:
            counts["disp_unchanged"] += 1
            self._mark_audited(session, payment, stamp_key="disputed_chain_audit_at")
        else:
            counts["disp_ambiguous"] += 1
            self._mark_audited(session, payment, stamp_key="disputed_chain_audit_at")
            logger.error(
                "Payment %s job %s is disputed but the chain state is ambiguous (releases %s refunds %s) -- adopting neither",
                payment.id,
                payment.job_id,
                sorted(releases),
                sorted(refunds),
            )

    async def _audit_disputed_settlements(self) -> dict[str, int]:
        counts = {
            "disp_adopted_released": 0,
            "disp_adopted_refunded": 0,
            "disp_unchanged": 0,
            "disp_ambiguous": 0,
            "disp_unreachable": 0,
        }
        with self._session_factory() as session:
            candidates = [p for p in self._find_disputed_settlements(session) if getattr(p, "job_id", None)]
            if not candidates:
                return counts
            from . import payments as _pm

            rpc = _pm.settings.blockchain_rpc_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                for payment in candidates:
                    if not self._audit_due(payment, stamp_key="disputed_chain_audit_at"):
                        continue
                    await self._audit_one_disputed(client, rpc, session, payment, counts)
        return counts

    # --- #3007: refunded-payment tx-hash audit ---------------------------------
    #
    # ``refund_payment`` and the stranded-escrow sweeper mark a payment
    # ``refunded`` from the refund POST's *submission* response. An
    # apply-rejected refund envelope leaves the row terminally refunded while
    # the escrow stays locked on-chain — and every automatic refund scan
    # excludes terminal rows, so nothing ever retries. This pass is the
    # coordinator-side confirmation reconciler for refunds, parallel to the
    # release audit above: it proves the recorded ``refund_transaction_hash``
    # sealed, adopts the real sealed hash when the recorded envelope died but
    # another refund landed, and — when the chain proves no refund exists —
    # reverts the row to ``settlement_failed`` so the refund sweeper that
    # owns the row's job state (stuck-escrow for terminal jobs, the stranded
    # pass for late-lock recoveries) can submit a fresh refund on its next
    # pass. The ZK escrow sweep never refunds — since #3079 it only *parks*
    # held rows into ``settlement_failed``, so a row already there is outside
    # its candidate set and stays an operator decision. ``settlement_failed`` is the honest
    # state: a settlement leg failed terminally at this layer while the
    # funds remain escrowed and refundable; it is outside HELD_STATES so no
    # release path can pick the row up in the meantime.

    def _find_unsealed_refund_hashes(self, session: Any) -> list[Any]:
        """Refunded payments whose recorded refund hash is old enough to have sealed."""
        newest = datetime.now(UTC) - timedelta(days=30)
        cutoff = (datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)).replace(tzinfo=None)
        stmt = (
            select(JobPayment)
            .where(JobPayment.status == "refunded")
            .where(JobPayment.refund_transaction_hash.is_not(None))  # type: ignore[union-attr]
            .where(JobPayment.refunded_at.is_not(None))  # type: ignore[union-attr]
            .where(JobPayment.refunded_at < cutoff)  # type: ignore[operator]
            .where(JobPayment.refunded_at > newest.replace(tzinfo=None))  # type: ignore[operator]
            .order_by(JobPayment.refunded_at.desc())  # type: ignore[union-attr]
        )
        return self._audit_candidates(session, stmt, "refund_hash_audit_at")

    @staticmethod
    def _requeue_dead_refund(session: Any, payment: Any, recorded: str, counts: dict[str, int]) -> None:
        """Return a proven-dead refund row to a retryable settlement state.

        The recorded hash never sealed and no other ESCROW_REFUND exists for
        the job, so the escrow is still locked: the payment goes back to
        ``settlement_failed`` with the dead hash cleared, which puts it back
        inside REFUNDABLE_STATES for the refund sweepers. The escrow row's
        refunded flags are rolled back to match — the money never moved.

        A stranded late-lock recovery (#2996) reaches ``refunded`` without
        ``escrowed_at`` or a ``job.payment_id`` attachment, so the ordinary
        and ZK queues cannot see it after requeue; the stranded-escrow
        sweeper re-picks exactly those rows by ``job_id`` (#3031).

        #3033: the chain reads ran against the hash snapshotted before the
        awaits — another worker may have persisted a *newer* refund attempt
        (and re-marked the row refunded) in the meantime. The CAS below
        requires the recorded hash to still be the one this audit probed;
        a mismatched attempt is left completely untouched, along with its
        job/escrow bookkeeping.
        """
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        if payment.status != "refunded" or payment.refund_transaction_hash != recorded:
            return
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        meta["refund_hash_rejected"] = {"hash": recorded, "at": now.isoformat()}
        meta["refund_hash_audit_at"] = now.isoformat()
        payment.status = SETTLEMENT_FAILED
        payment.refund_transaction_hash = None
        payment.refunded_at = None
        payment.meta_data = meta
        payment.updated_at = now
        session.add(payment)
        job = session.get(Job, payment.job_id)
        if job is not None:
            # Mirror the status only when the job is attached to this
            # payment — a displaced row (job.payment_id points at a newer
            # payment) must not overwrite that payment's denormalized status
            # (#3031).
            if getattr(job, "payment_id", None) in (None, payment.id):
                job.payment_status = SETTLEMENT_FAILED
                session.add(job)
        escrow = session.execute(select(PaymentEscrow).where(PaymentEscrow.payment_id == payment.id)).scalars().first()
        if escrow:
            escrow.is_refunded = False
            escrow.is_active = True
            escrow.refunded_at = None
            session.add(escrow)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts["refund_requeued"] += 1
        logger.warning(
            "Payment %s refund hash %s never sealed and no ESCROW_REFUND exists for job %s "
            "-- requeued to settlement_failed for refund retry",
            payment.id,
            recorded,
            payment.job_id,
        )

    @staticmethod
    def _readopt_refund_hash(session: Any, payment: Any, recorded: str, new_hash: str, counts: dict[str, int]) -> None:
        # sync Session (sqlmodel)
        session.refresh(payment)  # ratchet: unawaited-async
        # #3033: same attempt-CAS as the requeue — adopting the sealed
        # replacement is only valid while the row still carries the hash
        # this audit actually probed. A newer attempt's hash is never
        # overwritten by stale evidence.
        if payment.status != "refunded" or payment.refund_transaction_hash != recorded:
            return
        meta = dict(payment.meta_data or {})
        meta["refund_tx_hash_corrected"] = {
            "from": recorded,
            "to": new_hash,
            "at": datetime.now(UTC).isoformat(),
        }
        meta["refund_hash_audit_at"] = datetime.now(UTC).isoformat()
        payment.refund_transaction_hash = new_hash
        payment.meta_data = meta
        payment.updated_at = datetime.now(UTC)
        session.add(payment)
        # sync Session (sqlmodel)
        session.commit()  # ratchet: unawaited-async
        counts["refund_hash_readopted"] += 1
        logger.warning(
            "Payment %s refund hash corrected for job %s: %s -> %s (recorded envelope never sealed)",
            payment.id,
            payment.job_id,
            recorded,
            new_hash,
        )

    async def _audit_one_refund_hash(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        counts: dict[str, int],
    ) -> None:
        recorded = payment.refund_transaction_hash
        state = await self._recorded_hash_state(client, rpc, recorded, "ESCROW_REFUND")
        if state is None:
            counts["refund_hash_unreachable"] += 1
        elif state:
            counts["refund_hash_ok"] += 1
            self._mark_audited(
                session,
                payment,
                "refund_hash_audit_at",
                attempt_field="refund_transaction_hash",
                expected_hash=recorded,
            )
        else:
            await self._audit_missing_refund_hash(client, rpc, session, payment, recorded, counts)

    async def _audit_missing_refund_hash(
        self,
        client: httpx.AsyncClient,
        rpc: str,
        session: Any,
        payment: Any,
        recorded: str,
        counts: dict[str, int],
    ) -> None:
        sealed = await self._sealed_settlement_hashes(client, rpc, payment.job_id, "ESCROW_REFUND")
        if sealed is None:
            counts["refund_hash_unreachable"] += 1
            return
        sealed.discard(recorded)
        if len(sealed) == 1:
            self._readopt_refund_hash(session, payment, recorded, sealed.pop(), counts)
        elif not sealed:
            self._requeue_dead_refund(session, payment, recorded, counts)
        else:
            counts["refund_hash_ambiguous"] += 1
            self._mark_audited(
                session,
                payment,
                "refund_hash_audit_at",
                attempt_field="refund_transaction_hash",
                expected_hash=recorded,
            )
            logger.error(
                "Payment %s job %s has multiple sealed ESCROW_REFUND hashes %s -- leaving recorded %s",
                payment.id,
                payment.job_id,
                sorted(sealed),
                recorded,
            )

    async def _audit_refund_hashes(self) -> dict[str, int]:
        """Verify each refunded payment's recorded hash actually sealed.

        Same contract as the release audit, with one deliberate difference:
        a released payment with no sealed release is a critical anomaly (the
        audit never guesses), while a refunded payment whose hash died with
        no sealed ESCROW_REFUND behind it is *recoverable* — the escrow is
        still locked, so the row is requeued for the refund sweepers instead
        of being left terminally refunded forever (#3007).
        """
        counts = {
            "refund_hash_ok": 0,
            "refund_hash_readopted": 0,
            "refund_requeued": 0,
            "refund_hash_ambiguous": 0,
            "refund_hash_unreachable": 0,
        }
        with self._session_factory() as session:
            candidates = [p for p in self._find_unsealed_refund_hashes(session) if getattr(p, "refund_transaction_hash", None)]
            if not candidates:
                return counts
            from . import payments as _pm

            rpc = _pm.settings.blockchain_rpc_url.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                for payment in candidates:
                    if not self._audit_due(payment, "refund_hash_audit_at"):
                        continue
                    await self._audit_one_refund_hash(client, rpc, session, payment, counts)
        return counts

    async def run_once(self) -> dict[str, int]:
        """One reconciliation pass. Returns counts for logging and tests."""
        from .payments import PaymentService

        counts = {"retried": 0, "settled": 0, "failed": 0, "refunded": 0, "deferred": 0, "opened": 0}
        scanned = 0
        with self._session_factory() as session:
            candidates = self._find_unsettled(session)
            scanned = len(candidates)
            for job in candidates:
                if not job.payment_id:
                    continue
                # #5205: a stored operator refund decision owns the row. The
                # jobs this reconciler sees never pass through the acceptance
                # sweeper (window 0/disabled/failed-to-open), so without this
                # the release pays the provider over the operator's ruling —
                # and if the refund leg is then dropped, the release is the
                # only one left. Finish the refund instead; the withdraw
                # route is the operator's way back to a normal release.
                from .payments_refund import active_refund_decision, finish_refund_decision

                payment_row = session.get(JobPayment, job.payment_id)
                decision = active_refund_decision(getattr(payment_row, "meta_data", None))
                if decision is not None:
                    outcome = await finish_refund_decision(session, job, payment_row, decision)
                    if outcome == "refunded":
                        job.payment_status = "refunded"
                        session.add(job)
                        session.commit()  # ratchet: unawaited-async — sqlmodel Session.commit is sync
                    counts[outcome] += 1
                    continue
                # #5135: the acceptance window applies here too. A completed
                # job whose payment is still ``escrowed`` never got its
                # window — releasing now would end the buyer's review right
                # minutes after completion, which is what the window exists
                # to prevent (#5082 fixed this only for rows already
                # pending_acceptance). With the window switched on, hand the
                # row to the acceptance sweeper instead: stamp a fresh window
                # when none ever opened, preserve recorded evidence when it
                # did. One sweep cycle later the sweeper settles it — release
                # is never urgent enough to skip the buyer's pause.
                window = window_seconds_for(getattr(job, "constraints", None))
                if window > 0:
                    if payment_row is not None and getattr(payment_row, "status", None) == "escrowed":
                        meta = payment_row.meta_data if isinstance(payment_row.meta_data, dict) else {}
                        if deadline_from(meta) is None:
                            payment_row.meta_data = opened_window(meta, window)
                        payment_row.status = PENDING_ACCEPTANCE
                        payment_row.updated_at = datetime.now(UTC).replace(tzinfo=None)
                        session.add(payment_row)
                        job.payment_status = PENDING_ACCEPTANCE
                        session.add(job)
                        session.commit()  # ratchet: unawaited-async
                        counts["opened"] += 1
                        logger.info(
                            "Reconciler opened the never-opened acceptance window for job %s instead of releasing payment %s",
                            job.id,
                            job.payment_id,
                        )
                        continue
                counts["retried"] += 1
                try:
                    settled = await PaymentService(session).release_payment(
                        job.client_id, job.id, job.payment_id, reason="Settlement reconciliation retry"
                    )
                except _OPS_ERRORS as e:
                    counts["failed"] += 1
                    logger.error("Reconciliation raised for job %s: %s", job.id, e)
                    continue
                if settled:
                    job.payment_status = "released"
                    session.add(job)
                    # sync Session (sqlmodel)
                    session.commit()  # ratchet: unawaited-async
                    counts["settled"] += 1
                    logger.info("Reconciled escrow settlement for job %s", job.id)
                else:
                    counts["failed"] += 1
                    logger.warning("Job %s still unsettled after retry; leaving it escrowed", job.id)
        counts.update(await self._audit_release_hashes())
        counts.update(await self._audit_refund_hashes())
        counts.update(await self._audit_failed_settlements())
        counts.update(await self._audit_disputed_settlements())
        # Heartbeat. A pass with nothing to do logs nothing else, so at info level
        # "ran clean" and "the task died" are indistinguishable. Debug so a normal
        # deployment stays quiet but an operator can prove the loop is alive.
        logger.debug(
            "Settlement reconciliation pass complete: scanned=%s retried=%s settled=%s failed=%s "
            "hash_ok=%s hash_readopted=%s hash_unbacked=%s hash_ambiguous=%s hash_unreachable=%s "
            "refund_hash_ok=%s refund_hash_readopted=%s refund_requeued=%s "
            "refund_hash_ambiguous=%s refund_hash_unreachable=%s",
            scanned,
            counts["retried"],
            counts["settled"],
            counts["failed"],
            counts["hash_ok"],
            counts["hash_readopted"],
            counts["hash_unbacked"],
            counts["hash_ambiguous"],
            counts["hash_unreachable"],
            counts["refund_hash_ok"],
            counts["refund_hash_readopted"],
            counts["refund_requeued"],
            counts["refund_hash_ambiguous"],
            counts["refund_hash_unreachable"],
        )
        return counts

    async def run_forever(self) -> None:
        logger.info(
            "Escrow settlement reconciler started: interval=%ss min_age=%ss batch=%s",
            self.interval_seconds,
            self.min_age_seconds,
            self.batch_size,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except _OPS_ERRORS as e:
                logger.error("Settlement reconciliation pass failed: %s", e)
                continue
            if counts["retried"]:
                logger.info(
                    "Settlement reconciliation: retried=%s settled=%s failed=%s",
                    counts["retried"],
                    counts["settled"],
                    counts["failed"],
                )
