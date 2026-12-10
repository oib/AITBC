"""Payment funding: quote evaluation, payment creation, EVM receipt verification"""

from __future__ import annotations

import os
import time

from aitbc_shared import JobPayment
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from fastapi import HTTPException, status
from starlette.concurrency import run_in_threadpool


from aitbc.aitbc_logging import get_logger

from aitbc.market.energy_pricing import (
    EnergyQuote,
    EnergyPricingError,
    SettlementRoute,
    evaluate_quote,
)
from aitbc.utils.units import units_to_token
from ....schemas import JobPaymentCreate
from ...infrastructure.domain.job import Job

from .payments_helpers import (
    _ops_error_types,
    _bind_evm_agreement_or_fail,
    _fail_evm_payment,
    _resolve_authoritative_inputs,
    _validate_evm_receipt_target,
)

from sqlalchemy.exc import IntegrityError

from .payments_core import (
    _is_job_payment_job_id_unique_violation,
    _payment_order_key,
)
from .payments_helpers import _evm_tx_hash, _rebuild_evm_quote, _rebuild_payment_data
from .payments_escrow import PaymentEscrowMixin
from ..provider_binding import same_address

logger = get_logger(__name__)

# #3070 CRIT-1: minimal ABI for the AIPowerRental readback that binds a
# verified receipt to agreement terms. getRentalAgreement uses the same flat
# (non-tuple) output layout the CLI relies on — the deployed struct head is
# returned inline, which tuple-typed decoding cannot read (#2756 respin).
_EVM_RENTAL_READBACK_ABI: list[dict[str, Any]] = [
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "getRentalAgreement",
        "outputs": [
            {"name": "agreementId", "type": "uint256"},
            {"name": "provider", "type": "address"},
            {"name": "consumer", "type": "address"},
            {"name": "duration", "type": "uint256"},
            {"name": "price", "type": "uint256"},
            {"name": "startTime", "type": "uint256"},
            {"name": "endTime", "type": "uint256"},
            {"name": "platformFee", "type": "uint256"},
            {"name": "status", "type": "uint8"},
            {"name": "gpuModel", "type": "string"},
            {"name": "computeUnits", "type": "uint256"},
            {"name": "performanceProof", "type": "bytes32"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "agreementQuoteDigest",
        "outputs": [{"name": "", "type": "bytes32"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        # #3515: public mapping getter for the agreement's DisputeInfo —
        # (exists, initiator, reason, disputeTime, resolved, resolutionAmount).
        # Read only when the agreement status is Disputed (3): a resolved
        # dispute means the deposit already moved, so the agreement is no
        # longer escrowed even though the pre-#3515 contract leaves status 3.
        "inputs": [{"name": "", "type": "uint256"}],
        "name": "disputes",
        "outputs": [
            {"name": "exists", "type": "bool"},
            {"name": "initiator", "type": "address"},
            {"name": "reason", "type": "string"},
            {"name": "disputeTime", "type": "uint256"},
            {"name": "resolved", "type": "bool"},
            {"name": "resolutionAmount", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
]

# RentalStatus values that prove the agreement was actually funded (the
# receipt's AgreementStarted event comes from startRental). Created means the
# receipt lied; Cancelled/Expired never reached funding. Disputed (3) is in
# the live set on purpose: disputeRental requires Active, so a Disputed
# agreement PROVES it was funded — a dispute filed between startRental and
# the coordinator's readback must not fail a valid escrowed payment. Reading
# at ``latest`` (not the receipt block) is safe for the same reason: the only
# funded->unfunded transition is impossible, and Completed stays acceptable
# because settlement may already have run.
_EVM_AGREEMENT_LIVE_STATUSES = frozenset({1, 2, 3})

# The JobPaymentCreate.amount validator rounds to 8 decimal places; the agreed
# price stored on the job may carry more, so the payable amount is the agreed
# price at the payment schema's own precision.
_PAYMENT_AMOUNT_QUANTUM = Decimal("0.00000001")

# #3068: the EVM rental lane stays dormant by default — a verified payment
# lands in "confirmed" and, while #3070 CRIT-2 added the settlement mirror
# (dispatch gate + EvmSettlementSweeper + participant CLI), the lane still
# needs the hardened contract deployed and the remaining activation items
# in docs/contracts/evm-rental-activation.md closed before real funds move.
# Accepting new EVM-route funding without that would lock buyer capital
# against infrastructure that is not yet proven end-to-end. This flag is
# the deliberate opt-in for operators running the lane knowingly (e.g.
# against a patched contract on a test chain).
_EVM_RENTAL_ENABLED = os.getenv("COORDINATOR_EVM_RENTAL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _evm_agreement_mismatches(
    agreement: Any,
    onchain_digest: Any,
    payment: JobPayment,
    payment_data: JobPaymentCreate,
    quote: EnergyQuote,
) -> list[str] | None:
    """#3070 CRIT-1: diff a read-back agreement against the signed quote.

    Returns the list of mismatches (empty = bound), or None when the
    readback tuple is malformed and cannot be interpreted at all.
    """
    mismatches: list[str] = []
    try:
        status = int(agreement[8])
        if status not in _EVM_AGREEMENT_LIVE_STATUSES:
            mismatches.append(f"agreement status {status} is not a funded rental")
        # Respin #3070: well-formed operator-signed quotes always carry
        # provider/buyer and the funding path always stamps
        # ``energy_buyer_charge_units`` — an absent required field is a
        # mismatch (fail-closed), never a silent skip.
        if not quote.provider or not same_address(str(agreement[1]), quote.provider):
            mismatches.append(f"agreement provider {agreement[1]} != quote provider {quote.provider!r}")
        buyer = payment_data.buyer_address or quote.buyer
        if not buyer or not same_address(str(agreement[2]), buyer):
            mismatches.append(f"agreement consumer {agreement[2]} != buyer {buyer!r}")
        if int(agreement[3]) != int(quote.duration_seconds):
            mismatches.append(f"agreement duration {agreement[3]} != quote {quote.duration_seconds}")
        if int(agreement[4]) != int(quote.principal_units):
            mismatches.append(f"agreement price {agreement[4]} != quote principal {quote.principal_units}")
        if str(agreement[9]) != str(quote.model_id):
            mismatches.append(f"agreement model {agreement[9]!r} != quote model {quote.model_id!r}")
        meta = payment.meta_data or {}
        charge_mismatch = _evm_buyer_charge_mismatch(agreement, meta)
        if charge_mismatch is not None:
            mismatches.append(charge_mismatch)
        digest_hex = (
            onchain_digest.hex() if isinstance(onchain_digest, (bytes, bytearray)) else str(onchain_digest).removeprefix("0x")
        )
        if digest_hex.lower() != quote.digest_sha256().hex():
            mismatches.append("agreement quoteDigest does not match this quote")
    except (IndexError, TypeError, ValueError):
        return None
    return mismatches


def _evm_buyer_charge_mismatch(agreement: Any, meta: dict[str, Any]) -> str | None:
    """Bind the agreement's price+platformFee total to the recorded buyer charge.

    Respin #3070: ``energy_buyer_charge_units`` is stamped by the funding path
    for every protected payment — its absence is a mismatch (fail-closed),
    not a skipped check. May raise ValueError/TypeError on malformed tuple
    fields; the caller's try maps that to a pending (unreadable) outcome.
    """
    buyer_charge = meta.get("energy_buyer_charge_units")
    total = int(agreement[4]) + int(agreement[7])
    if buyer_charge is None:
        return "payment meta lacks energy_buyer_charge_units"
    if total != int(buyer_charge):
        return f"agreement total {total} != quote buyer charge {buyer_charge}"
    return None


class PaymentFundingMixin(PaymentEscrowMixin):
    """Mixin: payment service methods (split from payments.py; pure code motion)."""

    def _payment_meta(self, payment_data: JobPaymentCreate) -> dict[str, Any]:
        """Collect the caller-supplied payment fields to persist in meta_data."""
        meta: dict[str, Any] = {}
        if payment_data.provider_address:
            meta["provider_address"] = payment_data.provider_address
        if payment_data.buyer_agent_id:
            meta["buyer_agent_id"] = payment_data.buyer_agent_id
        if payment_data.provider_agent_id:
            meta["provider_agent_id"] = payment_data.provider_agent_id
        # G1: the advertised terms, stored as strings beside the payee they name.
        # Without them a released escrow records only the total, and there is no
        # way to check afterwards that it matched the offer the buyer saw.
        if payment_data.offer_id:
            meta["offer_id"] = payment_data.offer_id
        if payment_data.offer_unit_price is not None:
            meta["offer_unit_price"] = str(payment_data.offer_unit_price)
        if payment_data.offer_price_unit:
            meta["offer_price_unit"] = payment_data.offer_price_unit
        if payment_data.offer_quantity is not None:
            meta["offer_quantity"] = str(payment_data.offer_quantity)
        # #2371: the buyer signs market_job_id into the ESCROW_LOCK payload;
        # the rebuilt tx must carry it verbatim or the signature never verifies.
        if payment_data.market_job_id:
            meta["market_job_id"] = payment_data.market_job_id
        return meta

    def _check_quote_job_binding(self, job: Job, quote: EnergyQuote) -> None:
        """§4.6: bind the quote to the actual GPU resource and job terms.

        The job's energy fields are set at quote time by the GPU quote
        endpoint; verifying them here prevents a buyer from swapping
        the quote for a different resource/duration after the job was
        created.
        """
        if not job.protected:
            return
        if job.resource_id and quote.resource_id != job.resource_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Energy quote resource_id {quote.resource_id} does not match job resource_id {job.resource_id}",
            )
        if job.model_id and quote.model_id != job.model_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Energy quote model_id {quote.model_id} does not match job model_id {job.model_id}",
            )
        if job.gpu_count is not None and quote.gpu_count != job.gpu_count:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Energy quote gpu_count {quote.gpu_count} does not match job gpu_count {job.gpu_count}",
            )
        if job.duration_seconds is not None and quote.duration_seconds != job.duration_seconds:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Energy quote duration {quote.duration_seconds}s does not match job duration {job.duration_seconds}s",
            )

    def _evaluate_energy_quote(self, quote: EnergyQuote, meta: dict[str, Any]) -> Decimal:
        """Verify the operator signature and evaluate against the oracle snapshot.

        Returns the exact buyer charge converted to AITBC for display.
        """
        # Resolve via the facade module: tests patch ``payments.settings``.
        from . import payments as _pm

        # A-4: Verify the operator signature against the configured operator
        # address so a self-attested quote cannot fund a rental.
        # Fail-closed: if ENERGY_OPERATOR_ADDRESS is not set, reject.
        if not _pm.settings.energy_operator_address:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ENERGY_OPERATOR_ADDRESS is not configured; refusing protected funding",
            )
        if not quote.verify_operator_signature(_pm.settings.energy_operator_address):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Energy quote operator signature is missing or invalid",
            )
        # Evaluate against the authoritative oracle snapshot rather than
        # the quote's embedded profile/rate. This prevents a caller from
        # embedding arbitrary terms and funding below the real floor.
        authoritative_profile, authoritative_rate = _resolve_authoritative_inputs(quote, self.session)
        result = evaluate_quote(
            quote=quote,
            profile=authoritative_profile,
            rate=authoritative_rate,
            now=int(time.time()),
            max_rate_age_seconds=_pm.settings.energy_max_rate_age_seconds,
        )
        if not result.approved:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Quote refused: {result.refusal_reason} ({result.refusal_code})",
            )
        if result.breakdown is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Quote evaluation did not return a funding breakdown",
            )
        # The display amount is the exact buyer charge converted to AITBC.
        meta["energy_quote"] = quote.to_dict(include_signature=True)
        meta["energy_quote_digest"] = quote.digest_sha256().hex()
        meta["energy_buyer_charge_units"] = result.breakdown.buyer_charge_units
        meta["energy_provider_credit_units"] = result.breakdown.provider_credit_units
        meta["energy_platform_fee_units"] = result.breakdown.platform_fee_units
        meta["energy_net_floor_units"] = result.breakdown.net_units
        meta["energy_settlement_route"] = quote.settlement_route.value
        meta["energy_is_protected"] = True
        # #3068: quote units are denominated in settlement_unit_scale atomic
        # units — 36M/AIT native, 1e18/AIT for the ERC-20 — not always the
        # native compute-unit scale units_to_ait assumes.
        return units_to_token(result.breakdown.buyer_charge_units, quote.settlement_unit_scale)

    def _resolve_payment_quote(
        self,
        job: Job,
        job_id: str,
        payment_data: JobPaymentCreate,
        meta: dict[str, Any],
    ) -> tuple[Decimal, EnergyQuote | None]:
        """E1: validate the signed energy quote for fixed-duration GPU rentals.

        Returns the charge amount and the parsed quote (None when the payment
        is not protected/quote-backed).
        """
        if not (payment_data.protected or payment_data.energy_quote):
            self._bind_payment_terms(job, payment_data, meta)
            return payment_data.amount, None
        if payment_data.payment_method not in ("aitbc_token", "evm"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Protected fixed-duration GPU rentals are only supported with aitbc_token or evm settlement",
            )
        if not payment_data.energy_quote:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Protected payment requires an energy quote",
            )
        try:
            quote = EnergyQuote.from_dict(payment_data.energy_quote)
        except EnergyPricingError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid energy quote: {exc}",
            ) from exc
        if quote.job_id != job_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Energy quote is bound to a different job",
            )
        self._check_quote_job_binding(job, quote)
        if quote.settlement_route == SettlementRoute.EVM and not _EVM_RENTAL_ENABLED:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "EVM rental settlement is not enabled on this coordinator: the lane has no "
                    "completion/dispute path yet, so funded rentals could never dispatch or settle "
                    "(set COORDINATOR_EVM_RENTAL_ENABLED to opt in)"
                ),
            )
        amount = self._evaluate_energy_quote(quote, meta)
        # The quote names the provider; fall back to it when the caller
        # did not supply an explicit provider_address.
        if not payment_data.provider_address and quote.provider:
            payment_data.provider_address = quote.provider
            meta["provider_address"] = quote.provider
        if not payment_data.buyer_address and quote.buyer:
            payment_data.buyer_address = quote.buyer
        return amount, quote

    def _bind_payment_terms(
        self,
        job: Job,
        payment_data: JobPaymentCreate,
        meta: dict[str, Any],
    ) -> None:
        """#3066: bind the funded amount and payee to the job's agreed terms.

        ``POST /v1/jobs`` validates the price against the offer quote (or the
        declared ``payment_amount``) and stores it on ``job.payment_amount`` —
        the immutable quote record. Payment creation never re-checked it, so a
        buyer could escrow-pay arbitrarily less than agreed and
        ``_sync_job_payment`` then overwrote the agreed price with the funded
        one. The amount must equal the agreed price at the payment schema's own
        precision; the payee must be the provider the job was priced against.
        """
        agreed = job.payment_amount
        if agreed is not None and agreed > 0:
            payable = agreed.quantize(_PAYMENT_AMOUNT_QUANTUM)
            if payment_data.amount != payable:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(f"payment amount {payment_data.amount} does not match the job's agreed price {payable}"),
                )
        bound_provider = job.provider_address
        if bound_provider:
            if payment_data.provider_address and not same_address(payment_data.provider_address, bound_provider):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"provider_address {payment_data.provider_address} does not match the "
                        f"provider this job was priced against ({bound_provider})"
                    ),
                )
            payment_data.provider_address = bound_provider
            meta["provider_address"] = bound_provider

    async def _route_escrow(
        self,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
        quote: EnergyQuote | None,
    ) -> None:
        """Create the escrow/verification appropriate to the payment method."""
        if payment_data.payment_method == "aitbc_token":
            try:
                escrow = await self._create_token_escrow(
                    payment,
                    payment_data,
                    buyer_address=payment_data.buyer_address,
                    provider_address=payment_data.provider_address,
                )
                if escrow is not None:
                    self.session.add(escrow)
            except _ops_error_types() as e:
                logger.warning("Token escrow not available, skipping payment: %s", e)
                payment.status = "skipped"
        elif payment_data.payment_method == "ethereum":
            escrow = await self._create_crypto_escrow(payment)
            if escrow is not None:
                self.session.add(escrow)
        elif payment_data.payment_method == "evm":
            # EVM protected rental: the buyer funds the rental directly
            # on-chain through AIPowerRental.startRental. The coordinator
            # verifies the transaction and records the agreement/escrow id
            # but does not sign or submit any transaction on the buyer's
            # behalf.
            # EVM payment creation is quote-gated upstream; callers guarantee it.
            await self._verify_evm_protected_payment(payment, payment_data, cast(EnergyQuote, quote))

    def _sync_job_payment(self, job: Job, payment: JobPayment, payment_data: JobPaymentCreate) -> None:
        """Keep the denormalized job row in step with the authoritative payment.

        G4: the dispatch gate in JobService reads job.payment_status, so every
        entry point that creates a payment has to leave it in step. Without this a
        client retrying a skipped escrow through POST /v1/payments would lock the
        funds but never clear the gate, and the job would sit queued until its TTL.
        """
        job.payment_id = payment.id
        job.payment_status = payment.status
        # D: keep the denormalized job row in sync with the authoritative
        # JobPayment row for display/listing purposes. Security and threshold
        # checks must use JobPayment.amount directly.
        # #3066: payment_amount is the agreed price recorded at job/quote time
        # and is bound to the funded amount by _bind_payment_terms — it must
        # never be overwritten by it. An unpriced job is priced by this
        # payment, so the funded amount is recorded only when none exists.
        if job.payment_amount is None:
            job.payment_amount = payment.amount
        job.payment_token = payment_data.currency
        # E1: copy the protected rental binding to the job for dispatch.
        if payment_data.protected and payment_data.energy_quote:
            try:
                quote = EnergyQuote.from_dict(payment_data.energy_quote)
            except EnergyPricingError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Invalid energy quote: {exc}",
                ) from exc
            job.protected = True
            job.resource_id = quote.resource_id
            job.model_id = quote.model_id
            job.gpu_count = quote.gpu_count
            job.duration_seconds = quote.duration_seconds
            job.energy_quote_snapshot = quote.to_dict(include_signature=False)

    def _payment_row_for_new_attempt(
        self,
        job_id: str,
        *,
        amount: Any,
        payment_data: JobPaymentCreate,
        meta: dict[str, Any] | None,
    ) -> JobPayment:
        """Reuse the sole F2 row or construct a new ``JobPayment``."""
        reusable = self.payment_row_for_job(job_id)
        if reusable is not None:
            self._reinit_payment_row_for_create(
                reusable,
                amount=amount,
                payment_data=payment_data,
                meta=meta,
                escrow_timeout_seconds=payment_data.escrow_timeout_seconds,
            )
            return reusable
        return JobPayment(
            job_id=job_id,
            amount=amount,
            currency=payment_data.currency,
            payment_method=payment_data.payment_method,
            expires_at=datetime.now(UTC) + timedelta(seconds=payment_data.escrow_timeout_seconds),
            meta_data=meta if meta else None,
        )

    def _commit_pending_payment_row(self, job_id: str) -> JobPayment | None:
        """Commit the staged row; on F2 unique violation return the stored row."""
        try:
            self.session.commit()
            return None
        except IntegrityError as exc:
            if not _is_job_payment_job_id_unique_violation(exc):
                raise
            self.session.rollback()
            stored = self.payment_row_for_job(job_id)
            if stored is None:
                raise
            logger.info(
                "Job %s payment insert lost race to %s; returning stored row",
                job_id,
                stored.id,
            )
            return stored

    async def _yield_to_earlier_live_payment(
        self,
        job: Job,
        job_id: str,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
    ) -> JobPayment | None:
        """Delete our pending row when a pre-F2 sibling sorts earlier (#2812)."""
        payment_key = _payment_order_key(payment)
        winner = await run_in_threadpool(self.earlier_live_payment, job_id, payment.id, payment_key)
        if winner is None:
            return None
        if payment.id != winner.id:
            await run_in_threadpool(self.session.delete, payment)
            await run_in_threadpool(self.session.commit)
        logger.info(
            "Job %s payment %s yielded to concurrent payment %s",
            job_id,
            payment.id,
            winner.id,
        )
        return await self._resume_pending_evm_payment(job, winner, payment_data)

    async def create_payment(self, client_id: str, job_id: str, payment_data: JobPaymentCreate) -> JobPayment:
        """Create a new payment for a job with ACID compliance"""
        job = await run_in_threadpool(self._require_owned_job, job_id, client_id)
        # #2812: one live payment per job. A retry with a fresh
        # Idempotency-Key (or a plain duplicate POST) must not open a second
        # escrow — return the row that already holds the job's funds.
        existing = await run_in_threadpool(self.live_payment_for_job, job_id)
        if existing is not None:
            logger.info(
                "Job %s already has live payment %s (%s); returning it",
                job_id,
                existing.id,
                existing.status,
            )
            return await self._resume_pending_evm_payment(job, existing, payment_data)
        # #2371: the signed lock binds this payment to a market job — it must
        # be the market job the coordinator job itself declared, or the alias
        # claim would authorize a token this job never asked for.
        declared_market_job = (job.payload or {}).get("market_job_id") if isinstance(job.payload, dict) else None
        if payment_data.market_job_id and payment_data.market_job_id != declared_market_job:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="market_job_id does not match the job's declared market job",
            )
        try:
            meta = self._payment_meta(payment_data)
            amount, quote = await run_in_threadpool(self._resolve_payment_quote, job, job_id, payment_data, meta)

            payment = await run_in_threadpool(
                self._payment_row_for_new_attempt,
                job_id,
                amount=amount,
                payment_data=payment_data,
                meta=meta,
            )
            # #3014: stage the EVM receipt binding *before* the pending-row
            # commit. The commit below is the crash boundary — a row that
            # commits without evm_tx_hash/quote binding is an orphan no
            # sweep or retry can resume (the buyer already funded the
            # on-chain agreement).
            if payment_data.payment_method == "evm" and quote is not None:
                self._stage_evm_payment_binding(payment, payment_data, quote)
            self.session.add(payment)
            # #2401: commit the pending row before the escrow network
            # window. _route_escrow holds the sqlite write lock across
            # chain POSTs + seal polling (135s observed in production),
            # starving every other writer past busy_timeout. Committing
            # here leaves only short write txns — same pattern as
            # _claim_release_attempt (#1824).
            raced = await run_in_threadpool(self._commit_pending_payment_row, job_id)
            if raced is not None:
                if await run_in_threadpool(self.live_payment_for_job, job_id) is not None:
                    return await self._resume_pending_evm_payment(job, raced, payment_data)
                return raced
            yielded = await self._yield_to_earlier_live_payment(job, job_id, payment, payment_data)
            if yielded is not None:
                return yielded
            await self._route_escrow(payment, payment_data, quote)
            self._sync_job_payment(job, payment, payment_data)
            self.session.add(job)
            await run_in_threadpool(self.session.commit)
            await run_in_threadpool(self.session.refresh, payment)
            logger.info("Payment created successfully: %s", payment.id)
            return payment
        except _ops_error_types() as e:
            await run_in_threadpool(self.session.rollback)
            logger.error("Failed to create payment: %s", e)
            raise

    def _evm_resume_target(
        self,
        job: Job,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
    ) -> tuple[EnergyQuote, JobPaymentCreate] | None:
        """Pick the quote + request fields a pending EVM row resumes with.

        #3014: rows committed before pre-commit staging lack the ``evm_*``
        meta — the buyer's retry resubmits the SAME receipt hash (no new
        spend), which is adopted once so the row becomes
        self-describing. A hash already stored on the row always wins:
        single-payment arbitration binds the original receipt, and a
        retry carrying a different ``evm_tx_hash`` does not rebind it.
        Returns None for non-EVM, non-pending, or hashless rows with no
        incoming hash — arbitration is untouched.
        """
        if payment.status != "pending" or payment.payment_method != "evm":
            return None
        quote = _rebuild_evm_quote(payment, job)
        if quote is None:
            return None
        stored_data = _rebuild_payment_data(payment, job)
        incoming_evm = payment_data.payment_method == "evm" and bool(payment_data.evm_tx_hash)
        if stored_data is not None and stored_data.evm_tx_hash is None and incoming_evm:
            effective = payment_data
        elif stored_data is not None:
            effective = stored_data
        else:
            return None
        if effective.evm_tx_hash is None:
            return None
        return quote, effective

    def _apply_resumed_evm_outcome(self, job: Job, payment: JobPayment, payment_data: JobPaymentCreate) -> None:
        """Persist the resumed verification outcome onto the job row."""
        if payment.status == "confirmed":
            self._sync_job_payment(job, payment, payment_data)
        elif payment.status == "failed":
            job.payment_status = "failed"
        if payment.status != "pending":
            self.session.add(job)

    async def _resume_pending_evm_payment(
        self,
        job: Job,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
    ) -> JobPayment:
        """#3014: resume verification for a pending EVM row found by arbitration.

        The interrupted-attach shape: the pending payment committed but
        ``job.payment_id`` / ``energy_quote_snapshot`` were never written.
        Re-verify the receipt and, on confirm, finish the job attach the
        first attempt missed. See ``_evm_resume_target`` for which receipt
        binds.
        """
        target = self._evm_resume_target(job, payment, payment_data)
        if target is None:
            return payment
        quote, effective = target
        if _evm_tx_hash(payment) is None:
            self._stage_evm_payment_binding(payment, effective, quote)
        verify_exc: HTTPException | None = None
        try:
            await run_in_threadpool(self._verify_evm_receipt, payment, effective, quote)
        except HTTPException as exc:
            # _fail_evm_payment already set status='failed' before raising.
            verify_exc = exc
        except _ops_error_types() as e:
            logger.warning("EVM payment resume re-verify raised for %s: %s", payment.id, e)
            return payment
        self._apply_resumed_evm_outcome(job, payment, effective)
        await run_in_threadpool(self.session.commit)
        await run_in_threadpool(self.session.refresh, payment)
        if verify_exc is not None:
            raise verify_exc
        return payment

    def _stage_evm_payment_binding(
        self,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
        quote: EnergyQuote,
    ) -> None:
        """Validate the EVM binding inputs and record them on the payment.

        #3014: runs before the pending-row commit so the committed row is
        self-describing — receipt hash, chain, contract and agreement ids
        must not depend on surviving the later ``_route_escrow`` window.
        """
        if not payment_data.evm_tx_hash:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="EVM protected payment requires evm_tx_hash",
            )
        if quote.settlement_route != SettlementRoute.EVM:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Energy quote settlement route is not evm",
            )
        # The agreement/escrow ids are optional but, when supplied, are
        # recorded for later release/refund coordination. Copy the dict —
        # meta_data is a plain JSON column, so in-place mutation of the
        # loaded dict is not tracked and the re-assignment below must be a
        # new object to reach the UPDATE.
        meta = dict(payment.meta_data or {})
        meta["evm_tx_hash"] = payment_data.evm_tx_hash
        meta["evm_chain_id"] = quote.evm_chain_id
        meta["evm_contract"] = quote.evm_contract
        if payment_data.evm_agreement_id is not None:
            meta["evm_agreement_id"] = payment_data.evm_agreement_id
        if payment_data.evm_escrow_id is not None:
            meta["evm_escrow_id"] = payment_data.evm_escrow_id
        meta["energy_settlement_route"] = quote.settlement_route.value
        meta["energy_is_protected"] = True
        payment.meta_data = meta

    async def _verify_evm_protected_payment(
        self,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
        quote: EnergyQuote,
    ) -> None:
        """Verify a buyer-submitted EVM rental transaction and record it.

        The buyer calls ``AIPowerRental.startRental(agreementId)`` directly
        on-chain, which transfers ERC-20 principal + fee from the buyer to
        the contract. The coordinator does **not** sign or submit this
        transaction; it only verifies the receipt and records the agreement
        and escrow ids so dispatch can proceed.

        Raises ``HTTPException`` if the transaction is missing, failed, or
        does not match the quote terms. The payment is left in ``pending``
        until the receipt confirms success, at which point it is marked
        ``confirmed``.
        """
        self._stage_evm_payment_binding(payment, payment_data, quote)
        await run_in_threadpool(self._verify_evm_receipt, payment, payment_data, quote)

    def _verify_evm_receipt(
        self,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
        quote: EnergyQuote,
    ) -> None:
        """Verify the buyer-submitted EVM rental transaction's receipt.

        Verify the on-chain transaction when an EVM RPC is configured.
        If no RPC is available (e.g. local dev), the payment is left
        pending for manual verification.
        """
        # Callers reject missing evm_tx_hash before this runs — re-narrow for mypy.
        evm_tx_hash = cast(str, payment_data.evm_tx_hash)
        # Resolve via the facade module: tests patch ``payments.settings``.
        from . import payments as _pm

        rpc_url = _pm.settings.eth_rpc_url
        if not rpc_url:
            logger.warning(
                "EVM RPC not configured; leaving EVM payment %s pending for manual verification",
                payment.id,
            )
            payment.status = "pending"
            return

        try:
            from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient

            rpc = EthereumRPCClient(EthereumConfig(rpc_url=rpc_url, network=str(_pm.settings.energy_pricing_chain_id)))
            receipt = rpc.get_transaction_receipt(evm_tx_hash)
            if receipt is None:
                payment.status = "pending"
                logger.info("EVM tx %s not yet mined; payment %s pending", evm_tx_hash, payment.id)
                return
            if int(receipt.get("status", 0)) != 1:
                _fail_evm_payment(
                    payment,
                    f"EVM transaction {evm_tx_hash} failed on-chain",
                )
            expected_contract = _validate_evm_receipt_target(payment, quote, receipt)
            agreement_id = _bind_evm_agreement_or_fail(payment, payment_data, quote, receipt, expected_contract)
            if not self._confirm_evm_agreement_terms(
                rpc,
                payment,
                payment_data,
                quote,
                expected_contract or (quote.evm_contract or ""),
                agreement_id,
            ):
                return
            payment.status = "confirmed"
            logger.info("EVM protected payment %s confirmed for job %s", payment.id, payment.job_id)
        except HTTPException:
            raise
        except _ops_error_types() as exc:
            logger.warning("EVM receipt verification failed for %s: %s", evm_tx_hash, exc)
            payment.status = "pending"

    def _confirm_evm_agreement_terms(
        self,
        rpc: Any,
        payment: JobPayment,
        payment_data: JobPaymentCreate,
        quote: EnergyQuote,
        contract: str,
        agreement_id: int,
    ) -> bool:
        """#3070 CRIT-1: read the funded agreement back and bind it to the quote.

        The receipt only proves *some* startRental succeeded on the rental
        contract. Before confirming, the agreement itself must match every
        term the signed quote attests: provider, consumer, duration, principal,
        total charge, model, live status — and the ``quoteDigest`` the
        hardened contract stores at creation must equal this quote's digest.
        A dust agreement naming the same provider can no longer pass.

        Fail-closed both ways: a mismatch fails the payment (422); an
        unreadable agreement (RPC error, pre-hardening contract without
        ``agreementQuoteDigest``) leaves it ``pending`` — never ``confirmed``.
        Returns True only when every binding check passed.
        """
        if not contract:
            logger.warning("EVM payment %s: no rental contract to read agreement %s back from", payment.id, agreement_id)
            payment.status = "pending"
            return False
        readback = self._read_evm_agreement(rpc, contract, agreement_id)
        if readback is None:
            payment.status = "pending"
            return False
        agreement, onchain_digest = readback

        # #3515: status Disputed (3) only proves the deposit is still held
        # while the dispute is unresolved. The patched contract leaves a
        # terminal status after resolveDispute, but the live pre-#3515
        # deployment keeps status 3 forever — there a resolved dispute means
        # the funds already moved (refund or award) and the agreement must
        # not pass as escrowed. Unreadable dispute state stays pending,
        # matching the fail-closed readback convention.
        try:
            agreement_status = int(agreement[8])
        except (IndexError, TypeError, ValueError):
            agreement_status = -1
        if agreement_status == 3:
            dispute_open = self._evm_dispute_open(rpc, contract, agreement_id)
            if dispute_open is None:
                logger.warning(
                    "EVM payment %s: dispute state for agreement %s unreadable — leaving pending",
                    payment.id,
                    agreement_id,
                )
                payment.status = "pending"
                return False
            if not dispute_open:
                _fail_evm_payment(
                    payment,
                    f"EVM agreement {agreement_id} dispute already resolved — deposit no longer escrowed",
                )

        mismatches = _evm_agreement_mismatches(agreement, onchain_digest, payment, payment_data, quote)
        if mismatches is None:
            logger.warning(
                "EVM payment %s: agreement %s readback malformed — leaving pending",
                payment.id,
                agreement_id,
            )
            payment.status = "pending"
            return False
        if mismatches:
            _fail_evm_payment(
                payment,
                f"EVM agreement {agreement_id} does not match the signed quote: " + "; ".join(mismatches),
            )
        return True

    @staticmethod
    def _read_evm_agreement(
        rpc: Any,
        contract: str,
        agreement_id: int,
    ) -> tuple[Any, Any] | None:
        """Fetch ``getRentalAgreement`` + ``agreementQuoteDigest``; None on RPC failure.

        Reads at ``latest`` (no block_identifier — archive-node avoidance is
        deliberate); safe because Disputed ∈ _EVM_AGREEMENT_LIVE_STATUSES, so
        no funded status can regress to an unfunded one after the receipt.
        """
        try:
            agreement = rpc.call_contract(contract, _EVM_RENTAL_READBACK_ABI, "getRentalAgreement", [agreement_id])
            onchain_digest = rpc.call_contract(contract, _EVM_RENTAL_READBACK_ABI, "agreementQuoteDigest", [agreement_id])
        except _ops_error_types() as exc:
            logger.warning(
                "EVM agreement %s readback from %s failed: %s",
                agreement_id,
                contract,
                exc,
            )
            return None
        return agreement, onchain_digest

    @staticmethod
    def _evm_dispute_open(rpc: Any, contract: str, agreement_id: int) -> bool | None:
        """#3515: True while the agreement's dispute is unresolved.

        Returns None when the dispute state cannot be read or decoded —
        the caller treats that as pending, never confirmed. Only called for
        status-Disputed agreements, so ``disputes`` always exists on-chain;
        ``exists == false`` is still reported as closed (fail-closed).
        """
        try:
            dispute = rpc.call_contract(contract, _EVM_RENTAL_READBACK_ABI, "disputes", [agreement_id])
        except _ops_error_types() as exc:
            logger.warning(
                "EVM dispute readback for agreement %s on %s failed: %s",
                agreement_id,
                contract,
                exc,
            )
            return None
        try:
            exists = bool(dispute[0])
            resolved = bool(dispute[4])
        except (IndexError, TypeError):
            return None
        return exists and not resolved
