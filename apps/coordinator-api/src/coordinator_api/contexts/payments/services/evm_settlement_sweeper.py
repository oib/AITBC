"""Mirror on-chain AIPowerRental settlement onto confirmed EVM payments (#3070 CRIT-2).

The EVM rental lane has no coordinator write path: ``completeRental``,
``disputeRental`` and ``cancelRental`` are ``onlyParticipant`` on the
contract, so the consumer/provider wallets call them directly (the
``aitbc market gpu agreement-settle|agreement-dispute|agreement-cancel``
runbook). Once the buyer's ``startRental`` receipt verifies, the funding
path lands the payment in ``confirmed`` — a state the dispatch gate now
accepts — and nothing else moves it.

This sweeper is the read side of that settlement: it polls
``getRentalAgreement`` for every confirmed *and disputed* EVM payment —
a ``disputed`` row must stay a candidate or a later ``resolveDispute``
(Completed/Cancelled) would never be mirrored and the payment would block
fresh ``create_payment`` calls forever (#4209) — and reconciles the
local row with the agreement's ``RentalStatus``:

- ``Completed`` → payment ``released``.
- ``Cancelled`` → payment ``refunded``. Post-funding this status is only
  reachable through ``resolveDispute`` in the consumer's favour (#3515:
  resolution flips ``agreement.status`` to a terminal state — provider win
  lands on ``Completed``, consumer win on ``Cancelled``), so the deposit
  went back to the buyer and the mirror must not stay dispatchable.
- ``Disputed`` → payment ``disputed``; a still-``Disputed`` agreement whose
  dispute reads ``resolved`` is a pre-#3515-contract defensive path
  (``resolveDispute`` paid out without flipping status) → ``released``.
- ``Active`` → untouched; the rental is still running.
- ``Created``/``Expired``/unreadable → stay ``confirmed``
  (fail closed — these are unreachable post-funding but are never guessed).

``job.payment_status`` follows the payment under the same single-payment
arbitration the verify sweeper uses (``job.payment_id`` must be unset or
already point at this payment).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import Session, col, select
from starlette.concurrency import run_in_threadpool

from aitbc.aitbc_logging import get_logger
from aitbc_shared import JobPayment

from ....storage.db import get_engine
from ...infrastructure.domain.job import Job
from .payments_helpers import _ops_error_types, _rebuild_evm_quote
from .payments_funding import _EVM_RENTAL_READBACK_ABI

logger = get_logger(__name__)

# Minimal ABI for AIPowerRental.getDisputeInfo — a single DisputeInfo tuple
# (exists, initiator, reason, disputeTime, resolved, resolutionAmount).
# Declared with components so web3 decodes the struct; the resolved flag is
# all the reconciler reads.
_EVM_DISPUTE_INFO_ABI: list[dict[str, Any]] = [
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "getDisputeInfo",
        "outputs": [
            {
                "name": "",
                "type": "tuple",
                "components": [
                    {"name": "exists", "type": "bool"},
                    {"name": "initiator", "type": "address"},
                    {"name": "reason", "type": "string"},
                    {"name": "disputeTime", "type": "uint256"},
                    {"name": "resolved", "type": "bool"},
                    {"name": "resolutionAmount", "type": "uint256"},
                ],
            }
        ],
        "stateMutability": "view",
        "type": "function",
    },
]

# AIPowerRental.RentalStatus (contracts/contracts/AIPowerRental.sol).
_AGREEMENT_CREATED = 0
_AGREEMENT_ACTIVE = 1
_AGREEMENT_COMPLETED = 2
_AGREEMENT_DISPUTED = 3
_AGREEMENT_CANCELLED = 4
# Created (0) and Expired (5) are never assigned post-funding; anything
# outside the mapped set fails closed below.

# DisputeInfo.resolved is the fifth component (index 4) of the decoded tuple.
_DISPUTE_RESOLVED_INDEX = 4
_DISPUTE_RESOLVED_NAME = "resolved"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def evm_settlement_sweeper_enabled() -> bool:
    """Whether the EVM settlement reconcile sweeper should run. Defaults to true."""
    return os.getenv("COORDINATOR_EVM_SETTLEMENT_SWEEP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


def _to_utc(dt: datetime | None) -> datetime | None:
    """Make a datetime comparable with ``datetime.now(UTC)``."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _agreement_id(payment: JobPayment) -> int | None:
    """The on-chain agreement id recorded at funding, or None when absent."""
    raw = (payment.meta_data or {}).get("evm_agreement_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _dispute_field(info: Any, index: int, name: str) -> Any:
    """Read one DisputeInfo field however web3 decoded the struct.

    ``call_contract`` returns whatever the ABI decode produced: a mapping
    (web3 AttributeDict is a dict subclass), a tuple/list for positional
    decoding, or an object with attributes. None means unreadable — callers
    must treat that as undecidable, never as a value.
    """
    if isinstance(info, dict):
        return info.get(name)
    try:
        return info[index]
    except (KeyError, IndexError, TypeError):
        return getattr(info, name, None)


class EvmSettlementSweeper:
    """Reconcile confirmed EVM payments against their on-chain agreement."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        min_age_seconds: int | None = None,
        batch_size: int | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("COORDINATOR_EVM_SETTLEMENT_SWEEP_INTERVAL_SECONDS", 60)
        # Give the funding verify and the participant's settlement tx a moment.
        self.min_age_seconds = min_age_seconds or _env_int("COORDINATOR_EVM_SETTLEMENT_SWEEP_MIN_AGE_SECONDS", 30)
        self.batch_size = batch_size or _env_int("COORDINATOR_EVM_SETTLEMENT_SWEEP_BATCH_SIZE", 25)
        self.dry_run = os.getenv("COORDINATOR_EVM_SETTLEMENT_SWEEP_DRY_RUN", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self._session_factory = session_factory or (lambda: Session(get_engine()))

    def _find_candidates(self, session: Any) -> list[tuple[Job, JobPayment]]:
        """Confirmed/disputed EVM payments with an agreement id, old enough to re-check.

        ``disputed`` rows stay candidates (#4209): the on-chain dispute can
        still resolve to Completed/Cancelled, and only this sweep mirrors
        that outcome back. Same discovery shape as the verify sweeper
        (#3014): the payment's own ``job_id`` is the binding and
        ``job.payment_id`` arbitration applies — a job already linked to a
        *different* payment is not this row's to reconcile.
        """
        stmt = (
            select(JobPayment)
            .where(col(JobPayment.status).in_(["confirmed", "disputed"]))
            .where(col(JobPayment.payment_method) == "evm")
        )
        cutoff = datetime.now(UTC) - timedelta(seconds=self.min_age_seconds)
        out: list[tuple[Job, JobPayment]] = []
        offset = 0
        while True:
            page = list(session.execute(stmt.order_by(JobPayment.id).offset(offset).limit(self.batch_size)).scalars().all())
            for payment in page:
                if _agreement_id(payment) is None:
                    continue
                created = _to_utc(payment.created_at)
                if created is not None and created >= cutoff:
                    continue
                job = session.get(Job, payment.job_id) if payment.job_id else None
                if job is None:
                    continue
                if job.payment_id is not None and job.payment_id != payment.id:
                    continue
                out.append((job, payment))
            if len(page) < self.batch_size:
                break
            offset += self.batch_size
        return out

    async def run_once(self) -> dict[str, int]:
        """One sweep. Returns counts for logging and tests."""
        counts = {"candidates": 0, "released": 0, "refunded": 0, "disputed": 0, "active": 0, "skipped": 0, "error": 0}
        with self._session_factory() as session:
            for job, payment in self._find_candidates(session):
                counts["candidates"] += 1
                counts[await self._reconcile(session, job, payment)] += 1
        logger.debug(
            "EVM settlement sweep complete: candidates=%s released=%s refunded=%s disputed=%s active=%s skipped=%s error=%s",
            counts["candidates"],
            counts["released"],
            counts["refunded"],
            counts["disputed"],
            counts["active"],
            counts["skipped"],
            counts["error"],
        )
        return counts

    async def _reconcile(self, session: Any, job: Job, payment: JobPayment) -> str:
        """Read one agreement's on-chain status and mirror it; return the counts key."""
        rpc, contract, agreement_id = self._rpc_target(payment, job)
        if rpc is None or contract is None or agreement_id is None:
            return "skipped"
        status_code = await self._read_agreement_status(rpc, contract, agreement_id)
        if status_code is None:
            return "error"
        outcome = await self._outcome_for_status(rpc, contract, agreement_id, status_code, payment)
        if outcome is None:
            return "error"
        if outcome == "active":
            return "active"
        if outcome == payment.status and job.payment_status == outcome:
            # Already mirrored (e.g. a still-Disputed agreement on a
            # disputed payment) — nothing to write; the resolved-transition
            # sweeps stay cheap instead of rewriting the row every tick.
            return "skipped"
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would mark EVM payment %s as %s (agreement %s status %s)",
                payment.id,
                outcome,
                agreement_id,
                status_code,
            )
            return "skipped"
        self._apply_outcome(session, job, payment, outcome)
        return outcome

    def _rpc_target(self, payment: JobPayment, job: Job) -> tuple[Any, str | None, int | None]:
        """Resolve (rpc client, contract, agreement id); Nones when unresolvable.

        Mirrors ``_verify_evm_receipt``: the RPC URL and chain come from
        ``payments.settings`` (tests patch that attribute), the contract is
        the recorded ``meta["evm_contract"]`` with the quote's ``evm_contract``
        as fallback, and the agreement id from ``meta["evm_agreement_id"]``.
        """
        from . import payments as _pm

        agreement_id = _agreement_id(payment)
        # The quote is only a fallback for the contract address — meta's
        # ``evm_contract`` (staged at funding) is authoritative, so a
        # confirmed row whose snapshot is unreadable can still reconcile.
        quote = _rebuild_evm_quote(payment, job)
        meta = payment.meta_data or {}
        contract = str(meta.get("evm_contract") or (quote.evm_contract if quote is not None else "") or "")
        rpc_url = _pm.settings.eth_rpc_url
        if agreement_id is None or not contract or not rpc_url:
            logger.debug(
                "EVM settlement sweep cannot resolve target for payment %s (agreement=%s contract=%s rpc=%s)",
                payment.id,
                agreement_id,
                bool(contract),
                bool(rpc_url),
            )
            return None, None, None
        try:
            from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient

            rpc = EthereumRPCClient(EthereumConfig(rpc_url=rpc_url, network=str(_pm.settings.energy_pricing_chain_id)))
        except _ops_error_types() as e:
            logger.warning("EVM settlement sweep cannot build RPC client for payment %s: %s", payment.id, e)
            return None, None, None
        return rpc, contract, agreement_id

    @staticmethod
    async def _read_agreement_status(rpc: Any, contract: str, agreement_id: int) -> int | None:
        """``getRentalAgreement`` status (index 8); None on RPC failure."""
        try:
            agreement = await run_in_threadpool(
                rpc.call_contract, contract, _EVM_RENTAL_READBACK_ABI, "getRentalAgreement", [agreement_id]
            )
            return int(agreement[8])
        except _ops_error_types() as e:
            logger.warning("EVM settlement readback for agreement %s failed: %s", agreement_id, e)
            return None

    @staticmethod
    async def _dispute_resolved(rpc: Any, contract: str, agreement_id: int) -> bool | None:
        """``getDisputeInfo.resolved``; None on RPC failure or malformed read."""
        try:
            info = await run_in_threadpool(
                rpc.call_contract, contract, _EVM_DISPUTE_INFO_ABI, "getDisputeInfo", [agreement_id]
            )
            resolved = _dispute_field(info, _DISPUTE_RESOLVED_INDEX, _DISPUTE_RESOLVED_NAME)
            # An unreadable field is undecidable — fail closed, never guess
            # "unresolved" (which would mark a possibly-settled payment disputed).
            if resolved is None:
                return None
            return bool(resolved)
        except _ops_error_types() as e:
            logger.warning("EVM dispute readback for agreement %s failed: %s", agreement_id, e)
            return None

    async def _outcome_for_status(
        self, rpc: Any, contract: str, agreement_id: int, status_code: int, payment: JobPayment
    ) -> str | None:
        """Map RentalStatus to the payment outcome; None when undecidable."""
        if status_code == _AGREEMENT_ACTIVE:
            return "active"
        if status_code == _AGREEMENT_COMPLETED:
            return "released"
        if status_code == _AGREEMENT_CANCELLED:
            # Post-funding Cancelled is only reachable via a consumer-win
            # resolveDispute (#3515) — cancelRental requires Created, which
            # a confirmed payment's agreement has already left. The deposit
            # went back to the buyer: mirror refunded, never stay confirmed
            # (a stuck-confirmed row would keep passing the dispatch gate
            # against a refunded rental).
            return "refunded"
        if status_code == _AGREEMENT_DISPUTED:
            resolved = await self._dispute_resolved(rpc, contract, agreement_id)
            if resolved is None:
                return None
            # Pre-#3515 contracts could leave a resolved dispute on a
            # still-Disputed agreement (resolveDispute paid out without
            # flipping status) — funds moved, so released. Unreachable on
            # the current contract, kept as a defensive read.
            return "released" if resolved else "disputed"
        logger.warning(
            "EVM payment %s: agreement %s on-chain status %s is not settleable; staying confirmed",
            payment.id,
            agreement_id,
            status_code,
        )
        return None

    def _apply_outcome(self, session: Any, job: Job, payment: JobPayment, outcome: str) -> None:
        """Persist the mirrored outcome and keep job.payment_status in step.

        Same arbitration as the verify sweeper's ``_sync_job``: a job already
        bound to a *different* payment keeps its binding — the mirror never
        overrides single-payment arbitration.
        """
        now = datetime.now(UTC)
        payment.status = outcome
        if outcome == "released":
            payment.released_at = now
        elif outcome == "refunded":
            payment.refunded_at = now
        payment.updated_at = now
        session.add(payment)
        session.refresh(job)
        if job.payment_id in (None, payment.id):
            job.payment_id = payment.id
            if job.payment_status != payment.status:
                job.payment_status = payment.status
            session.add(job)
        session.commit()
        logger.info(
            "EVM payment %s mirrored to %s from on-chain agreement %s",
            payment.id,
            outcome,
            (payment.meta_data or {}).get("evm_agreement_id"),
        )

    async def run_forever(self) -> None:
        logger.info(
            "EVM settlement sweeper started: interval=%ss min_age=%ss batch=%s dry_run=%s",
            self.interval_seconds,
            self.min_age_seconds,
            self.batch_size,
            self.dry_run,
        )
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                counts = await self.run_once()
            except asyncio.CancelledError:
                raise
            except _ops_error_types() as e:
                logger.error("EVM settlement sweep failed: %s", e)
                continue
            if counts["candidates"]:
                logger.info(
                    "EVM settlement sweep: candidates=%s released=%s refunded=%s disputed=%s active=%s skipped=%s error=%s",
                    counts["candidates"],
                    counts["released"],
                    counts["refunded"],
                    counts["disputed"],
                    counts["active"],
                    counts["skipped"],
                    counts["error"],
                )
