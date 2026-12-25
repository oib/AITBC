"""
MarketService market-job escrow settlement mixin.

Split from ``jobs.py`` (#1860): the escrow proof, CAS settlement writes
and release/refund paths live here; job lifecycle CRUD, disputes, access
tokens and health checks stay in ``jobs.py``.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import or_, update
from sqlmodel import col

from aitbc.aitbc_logging import get_logger
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.units import units_to_ait

from ...config import settings
from ...domain.market import MarketJob, MarketJobPayment

from .shared import (
    ESCROW_LOCKED_STATES,
    alias_lock_binds_market_job,
    direct_lock_ownership_proven,
    escrow_addresses_match,
    escrow_amount_matches,
    escrow_key_claimed_by_job,
    locked_escrow_matches,
    offer_provider_address,
    resolve_escrow_key,
)
from .jobs import _JobsMixin


def _validate_locked_escrow_amount(escrow: dict[str, Any], payment: MarketJobPayment, escrow_key: str) -> None:
    """The locked-amount half of the escrow proof: when the chain row
    carries an amount it must be this payment's — unreadable amounts are
    their own error, mismatches another, because the operator response
    differs (a garbled node answer is not a foreign escrow).

    #5221: the comparison is the shared one — in units, exact — the same
    rule the sweeper and access-token paths apply."""
    amount = escrow.get("amount")
    if amount is None:
        return
    try:
        locked = Decimal(str(amount))
    except Exception as e:
        raise ValueError(f"On-chain escrow for job {escrow_key} has an unreadable amount") from e
    if not locked.is_finite():
        raise ValueError(f"On-chain escrow for job {escrow_key} has an unreadable amount")
    if not escrow_amount_matches(amount, payment.amount):
        raise ValueError(f"On-chain escrow amount {locked} does not match job payment amount {payment.amount}")


def _require_successful_release(result: dict[str, Any] | None, job_id: str) -> dict[str, Any]:
    """The chain answer must be a settlement or a truthful inflight — nothing else.

    Returns the narrowed non-None result so the caller's field reads type-check.
    """
    if result is not None and result.get("inflight") and not result.get("success"):
        # #4491: the chain admitted the leg but it has not sealed
        # — not a failure, not a settlement. The caller gets the
        # truthful inflight answer (the endpoint maps it to 202);
        # the row stays escrowed and a later drive adopts the
        # same in-flight hash rather than double-submitting.
        raise EscrowReleaseInflight(job_id, result)
    if result is None or not result.get("success"):
        raise ValueError(f"Escrow release failed for job {job_id}: {result}")
    return result


class EscrowReleaseInflight(Exception):
    """The chain admitted the release leg but it has not sealed yet (#4491).

    Carries the chain's inflight payload so the endpoint can answer 202
    truthfully. Not a failure: the mutation is in flight exactly once.
    """

    def __init__(self, job_id: str, payload: dict) -> None:
        super().__init__(f"escrow release for job {job_id} is in flight (tx {payload.get('tx_hash')})")
        self.job_id = job_id
        self.payload = payload


logger = get_logger(__name__)


class EscrowRefundInflight(Exception):
    """The chain admitted the refund leg but it has not sealed yet (#5110).

    Twin of EscrowReleaseInflight: carries the chain's inflight payload so
    the endpoint can answer 202 truthfully. Not a failure: the mutation is
    in flight exactly once, and a retry dedups to the same hash.
    """

    def __init__(self, job_id: str, payload: dict) -> None:
        super().__init__(
            f"escrow refund for job {job_id} is in flight (tx {payload.get('refund_tx_hash') or payload.get('tx_hash')})"
        )
        self.job_id = job_id
        self.payload = payload


class EscrowReleaseNotYetSealed(Exception):
    """The chain refused escrow release with 425 — the lock is not yet
    sealed deeply enough. Retryable by definition: carries the chain's
    detail message and Retry-After hint so callers can answer in kind
    instead of surfacing a bare 500 (PLAY-MKT-RELEASE-425-AS-500-1)."""

    def __init__(self, detail: str, retry_after: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after = retry_after


def _release_not_yet_sealed(error: httpx.HTTPStatusError) -> EscrowReleaseNotYetSealed:
    detail = str(error)
    try:
        body = error.response.json()
        if isinstance(body, dict) and body.get("detail"):
            detail = str(body["detail"])
    except (ValueError, AttributeError):
        pass
    retry_after = error.response.headers.get("Retry-After") if error.response is not None else None
    return EscrowReleaseNotYetSealed(detail, retry_after)


class _JobsSettlementMixin(_JobsMixin):
    @staticmethod
    def _pin_payload(job: MarketJob, size: int | None, pin_tx_hash: str | None, provider_confirmed: bool) -> dict[str, Any]:
        """#1922: ``pinned``/``provider_confirmed`` are delivery evidence —
        only the signed provider attestation (``provider_confirmed=True``,
        gated by the route's wallet-signature + cid/size binding check) may
        set them. Unsigned pin-confirm reports stay informational: the
        caller's ``size``/``pin_tx_hash`` are recorded but never prove
        delivery."""
        payload = dict(job.payload or {})
        if provider_confirmed:
            payload["pinned"] = True
            payload["provider_confirmed"] = True
            # #1976: start of the buyer-acceptance window — a provider-signed
            # release is refused until it has elapsed. Kept across re-confirms
            # so the provider cannot restart (or backdate) the clock.
            payload.setdefault("provider_confirmed_at", datetime.now(UTC).replace(tzinfo=None).isoformat())
        if size is not None:
            payload["size"] = size
        if pin_tx_hash:
            payload["pin_tx_hash"] = pin_tx_hash
        return payload

    async def write_off_pending_payment(self, payment_id: str, *, reason: str, operator: str) -> dict[str, Any]:
        """#5150: ledger-first operator resolution for an unresolvable pending row.

        A pending payment whose lock lookup stays inconclusive past the
        escalation bound is money-truth caution with no resolution path —
        the sweep stamps ``operator_resolution_needed`` and stops probing,
        and this command is the way out. Ledger-first: the write-off record
        (operator, reason, time) lands in the payment meta in the SAME
        transaction as the status flip — never a raw db edit, never one
        without the other. The row flips to ``expired``, the same terminal
        state the proven-phantom path uses: no funds provably moved, so
        expiry rewrites no money.

        Refusals: anything but a ``pending`` row is not write-off-able —
        an escrowed payment is real locked money and a terminal row is
        already resolved. A missing reason is refused: the ledger entry
        is the point of the command.
        """
        if not reason or not reason.strip():
            raise ValueError("write-off requires a reason — the ledger entry is the point of the command")
        payment = await self.session.get(MarketJobPayment, payment_id)
        if payment is None:
            raise ValueError(f"Payment not found: {payment_id}")
        if payment.status != "pending":
            raise ValueError(f"write-off applies only to pending payments (never locked money); got status {payment.status!r}")
        # #5237: one last look at the chain before the books close. The sweep
        # adopts a locked escrow only while the payment is still pending, so a
        # lock that turned up after the last probe would stay locked on-chain
        # with the payment already closed — the exact split-brain the command
        # exists to resolve, inverted. A present lock in a non-terminal state
        # is funded money and refuses; a terminal verdict is not funded and an
        # unclear answer is what the command is for — both may still write off.
        job = await self.session.get(MarketJob, payment.job_id) if payment.job_id else None
        if job is not None:
            escrow_key = resolve_escrow_key(job)
            try:
                escrow = await self._rpc_client.verify_escrow(escrow_key)
            # rationale: the probe failing IS the unclear answer the command exists for — proceed
            except Exception as e:  # noqa: BLE001
                logger.info("write-off last-look probe inconclusive for payment %s (%s) — proceeding", payment_id, e)
                escrow = None
            if escrow and str(escrow.get("state") or "").lower() not in {"released", "refunded"}:
                raise ValueError(
                    f"the lock turned up on-chain in state {escrow.get('state')!r} — funded money, not a write-off; "
                    "the sweep adopts it into the settlement rail once the payment is left pending"
                )
        now = datetime.now(UTC).replace(tzinfo=None)
        meta = dict(payment.meta_data or {})
        meta["write_off"] = {
            "operator": operator,
            "reason": reason.strip(),
            "written_off_at": datetime.now(UTC).isoformat(),
        }
        meta.pop("operator_resolution_needed", None)
        # #5269: the terminal write is a compare-and-swap on pending — the
        # last look takes real time, and the sweep can adopt the lock into
        # escrowed while it is in flight. An unconditional write would
        # overwrite the adoption: the payment would say expired, the job
        # escrowed, the money locked on-chain, and the sweep only looks at
        # pending payments, so nothing would ever repair the split. Losing
        # the race refuses with the winning state named — the operator
        # learns the situation resolved itself.
        won = await self._cas_payment_status(
            payment_id, "pending", {"status": "expired", "meta_data": meta, "updated_at": now}
        )
        if not won:
            # rollback expires every cached object, so the re-read below is
            # the committed truth, not the stale identity-map copy.
            await self.session.rollback()
            fresh = await self.session.get(MarketJobPayment, payment_id)
            raise ValueError(
                f"write-off refused: payment {payment_id} is no longer pending — it is now "
                f"{(fresh.status if fresh else 'missing')!r}; the sweep adopted it while the last look was in flight. "
                "Nothing was written."
            )
        # The ORM object still carries the pre-CAS state — expire it so the
        # job-flip logic below and any caller read-back see the truth.
        await self.session.refresh(payment)
        if job is not None and job.payment_status == "pending":
            job.payment_status = "expired"
            job.updated_at = now
            self.session.add(job)
        await self.session.commit()
        logger.warning(
            "Operator %s wrote off pending payment %s as expired: %s",
            operator,
            payment_id,
            reason.strip(),
        )
        return {"payment_id": payment_id, "status": "expired", "write_off": meta["write_off"]}

    async def _cas_payment_status(self, payment_id: str, from_statuses: frozenset[str] | str, values: dict[str, Any]) -> bool:
        """#1790: conditional payment-status write — the from_status predicate
        in WHERE is the compare-and-swap; True iff this call won the flip."""
        if isinstance(from_statuses, str):
            status_pred = col(MarketJobPayment.status) == from_statuses
        else:
            status_pred = col(MarketJobPayment.status).in_(from_statuses)
        claim = await self.session.execute(
            update(MarketJobPayment)
            .where(col(MarketJobPayment.id) == payment_id, status_pred)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return getattr(claim, "rowcount", 0) == 1

    async def _cas_settle_terminal(
        self,
        job_id: str,
        *,
        allowed_states: set[str] | frozenset[str],
        job_values: dict[str, Any],
        payment: MarketJobPayment | None,
        payment_from_statuses: frozenset[str] | str,
        payment_values: dict[str, Any],
    ) -> dict[str, Any] | None:
        """#1835 F2: CAS the release/refund terminal writes.

        The payment flip and the job transition are conditional UPDATEs —
        the allowed-state set plus the no-open-dispute clause in WHERE are
        the compare-and-swap; a concurrent cancel/settle/dispute that
        committed during the RPC window wins. Returns None when the job CAS
        won (caller commits); on a lost race the transaction is rolled back
        (reverting the payment flip) and the winning job's dict is returned
        (#1790 pattern).
        """
        if payment is not None:
            await self._cas_payment_status(payment.id, payment_from_statuses, payment_values)
        claim = await self.session.execute(
            update(MarketJob)
            .where(
                col(MarketJob.id) == job_id,
                col(MarketJob.state).in_(allowed_states),
                or_(col(MarketJob.disputed_at).is_(None), col(MarketJob.dispute_cleared_at).is_not(None)),
            )
            .values(**job_values)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) == 1:
            return None
        await self.session.rollback()
        winner = await self.session.get(MarketJob, job_id)
        return self._job_to_dict(winner) if winner else {}

    async def _reconcile_settled_payment(
        self,
        payment_id: str | None,
        job_id: str,
        *,
        status: str,
        tx_hash: str | None,
        amount: Any,
        now: datetime,
        amount_field: str,
        hash_field: str,
        ts_field: str,
    ) -> None:
        """#2855: chain truth wins on a lost settle CAS.

        The escrow RPC already moved funds before the terminal CAS ran; when
        a concurrent transition wins the job CAS, the payment row must still
        record the on-chain outcome immediately — otherwise it stays
        ``escrowed``/``refund_pending`` and the sweeper can pay the opposite
        side (release AND refund) until the verdict adoption heals it.
        Predicate limits the write to non-terminal payment states; an
        already-terminal row is left alone. Takes scalar ids — the caller's
        ORM objects are expired by the CAS-loss rollback."""
        if payment_id is None:
            return
        values = self._settle_payment_values(
            status=status,
            tx_hash=tx_hash,
            amount=amount,
            now=now,
            amount_field=amount_field,
            hash_field=hash_field,
            ts_field=ts_field,
        )
        claim = await self.session.execute(
            update(MarketJobPayment)
            .where(
                col(MarketJobPayment.id) == payment_id,
                col(MarketJobPayment.status).in_(("escrowed", "refund_pending")),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) == 1:
            await self.session.execute(
                update(MarketJob)
                .where(col(MarketJob.id) == job_id)
                .values(payment_status=status, updated_at=now)
                .execution_options(synchronize_session=False)
            )
        await self.session.commit()

    @staticmethod
    def _settle_payment_values(
        *,
        status: str,
        tx_hash: str | None,
        amount: Any,
        now: datetime,
        amount_field: str,
        hash_field: str,
        ts_field: str,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {
            "status": status,
            hash_field: tx_hash,
            ts_field: now,
            "updated_at": now,
        }
        if amount is not None:
            values[amount_field] = Decimal(str(amount))
        return values

    @staticmethod
    def _refundable_job_states(payment: MarketJobPayment | None) -> set[str]:
        """#1835 F2: state set mirroring _guard_refund_settlement — QUEUED/
        RUNNING only when the payment is already refund_pending (cancel
        flagged it), never for a live escrowed payment."""
        states = {"FAILED", "CANCELED", "EXPIRED", "REFUNDED"}
        if payment is not None and payment.status == "refund_pending":
            # #2852: COMPLETED joins when the payment was adjudicated to
            # refund — mirrors the _guard_refund_settlement carve-out.
            states |= {"QUEUED", "RUNNING", "COMPLETED"}
        return states

    @staticmethod
    def _addresses_match(left: Any, right: Any) -> bool:
        """Best-effort address equality — delegates to the shared helper so
        the settlement mixin and the sweeper's pending-payment adoption
        (#2348) apply identical binding rules."""
        return escrow_addresses_match(left, right)

    async def _escrow_provider_expectation(self, job: MarketJob) -> tuple[str | None, bool] | None:
        """#4458: who this job's locked escrow must pay — ``(expected, required)``.

        ``MarketJob.provider_address`` is caller-writable at creation, so
        for offer-bound jobs the offer's ``SoftwareService`` row is the
        authority and the lock must name it (``required=True`` — an absent
        provider field is a mismatch, not a skip). Offers with no local row
        fall back to the job column with the legacy optional semantics.

        #4465: ``None`` means the offer's provider authority is ambiguous
        or the lookup failed — the caller must DENY. Falling back to the
        caller-writable job column here is exactly the self-dealt escrow
        bypass: an attacker-made ``plugin_id == offer_id`` collision
        degrades the resolver to "no authority" and the job column then
        names the attacker's own address.
        """
        offer_provider, offer_status = await offer_provider_address(self.session, job.offer_id)
        if offer_status in ("ambiguous", "error"):
            return None
        if offer_provider:
            return offer_provider, True
        return job.provider_address, False

    async def _require_locked_escrow(self, job: MarketJob, payment: MarketJobPayment) -> None:
        """#1564: the pending->escrowed flip needs on-chain escrow proof.

        The chain escrow is keyed by the market job id (``/rpc/escrow/{job_id}``)
        unless ``payload["escrow_job_id"]`` declares an alias key (#2737),
        so proof is: the escrow row exists, it is in a locked state (not
        created/released/refunded/expired), and — where the response and the
        job both name them — the locked amount and the buyer/provider parties
        match this job's payment record. Anything less used to flip the
        payment to ``escrowed`` on an HTTP call alone.
        """
        # #2608: the locked amount must also cover the offer's listed
        # minimum — comparing only to the caller-declared payment let a
        # dust escrow mint a valid access token on a priced offer.
        floor = await self._offer_price_floor(job)
        if floor is not None and payment.amount < floor:
            raise ValueError(f"Job payment amount {payment.amount} is below the offer's listed minimum {floor}")
        # #2737: the escrow may be keyed by an alias — ``payload["escrow_job_id"]``
        # names the on-chain job id when it differs from the market job id
        # (coordinator-rail host payments, ``ai submit`` tokens). The alias
        # must pass the same exclusivity + lock-binding checks the
        # access-token path enforces (#2325/#2326), or a caller could point
        # pin-confirm's pending->escrowed flip at a foreign escrow.
        escrow_key = resolve_escrow_key(job)
        if escrow_key != job.id and not await self._escrow_key_claimed_by_this_job(job, escrow_key):
            raise ValueError(f"Escrow key {escrow_key} is claimed by another market job")
        escrow = await self._fetch_locked_escrow(job, payment, escrow_key)
        if escrow_key != job.id:
            await self._require_alias_escrow_binding(job, escrow)
        elif not await direct_lock_ownership_proven(self._rpc_client, escrow, job):
            # #5165: the direct key is caller-chosen — without proof the job
            # may simply wear a foreign escrow's key. The proof is the
            # signed binding when the lock carries it, temporal ordering
            # for older locks. Everything caller-supplied was already
            # copyable; this is the first check the attacker cannot pass.
            raise ValueError(f"On-chain escrow is not proven to belong to job {job.id}")

    async def _fetch_locked_escrow(self, job: MarketJob, payment: MarketJobPayment, escrow_key: str) -> dict[str, Any]:
        """Fetch + validate the locked on-chain escrow for ``escrow_key``.

        Raises ValueError unless the escrow exists, is in a locked state,
        and its amount/parties match this job's payment record — the proof
        ``_require_locked_escrow`` demands before flipping pending ->
        escrowed. ``escrow_key`` is the market job id, or the
        ``payload["escrow_job_id"]`` alias (#2737).
        """
        escrow = await self._rpc_client.verify_escrow(escrow_key)
        if not escrow:
            raise ValueError(f"No on-chain escrow found for job {escrow_key}; payment cannot be marked escrowed")
        # Whitelist, not blacklist: the node reports contract states
        # (created/funded/job_started/job_completed/disputed/resolved/released/
        # refunded/expired) or the escrow row status (locked/released/refunded/
        # settlement_failed). Only the states where funds are actually locked
        # qualify — anything else (created-but-unfunded, settlement_failed,
        # terminal) must not flip the payment.
        state = str(escrow.get("state") or "").lower()
        if state not in ESCROW_LOCKED_STATES:
            raise ValueError(f"On-chain escrow for job {escrow_key} is not locked (state={state or 'unknown'})")
        _validate_locked_escrow_amount(escrow, payment, escrow_key)
        expectation = await self._escrow_provider_expectation(job)
        if expectation is None:
            raise ValueError(f"Offer provider authority for job {job.id} is ambiguous — escrow proof denied")
        expected_provider, provider_required = expectation
        for field, expected, required in (
            ("buyer", job.buyer_address, False),
            ("provider", expected_provider, provider_required),
        ):
            actual = escrow.get(field)
            if required and not actual:
                raise ValueError(f"On-chain escrow {field} is required for job {job.id}")
            if actual and expected and not self._addresses_match(actual, expected):
                raise ValueError(f"On-chain escrow {field} does not match job {job.id}")
        return escrow

    async def _require_alias_escrow_binding(self, job: MarketJob, escrow: dict[str, Any]) -> None:
        """#2326/#2737: extra proof an ``escrow_job_id`` alias claim needs.

        Same rule as ``_locked_escrow_matches``: alias claims re-check buyer
        presence+match (the party loop in ``_fetch_locked_escrow`` skips
        absent fields), and the signed ESCROW_LOCK tx must name this market
        job — without it the alias is an unverified caller claim.
        """
        actual = escrow.get("buyer")
        expected = job.buyer_address
        if not expected or not actual or not self._addresses_match(actual, expected):
            raise ValueError(f"On-chain escrow buyer does not match alias claim for job {job.id}")
        if not await self._alias_lock_binds_market_job(escrow, job):
            raise ValueError(f"On-chain escrow lock does not name market job {job.id}")

    async def _job_token_escrow_verified(self, job: MarketJob, payment: MarketJobPayment | None) -> bool:
        """#2322 MARKET-TOKEN-ESCROW-BIND-1: does this job have locked escrow?

        Shop access tokens (``GET /v1/market/access/{key}``) authorize paid
        shop work, so lifecycle state (QUEUED/RUNNING + TTL) is not enough —
        the escrow must be locked. Every payment status — above all ``pending``,
        which is what ``create_market_job`` writes and what the paid
        whisper/ffmpeg/ollama and ``ai submit`` flows keep for the life of
        the token (their escrow lives on-chain but nothing flips the DB row)
        — falls through to a live ``GET /rpc/escrow/{key}`` read applying the
        same locked-state whitelist, amount and party binding as the
        pin-confirm flip. The escrow is keyed by the market job id for the
        ``aitbc market run``/IPFS flows; ``ai submit`` transcribe registers
        its token record under a distinct ``ai_job_*`` id (so the market
        sweeper can never alias the coordinator escrow) and binds the real
        escrow via ``payload["escrow_job_id"]`` instead — the amount/party
        match still binds that proof to this job's declared terms.

        Fails closed: no payment row, an absent/unreadable escrow, a
        non-locked state, or an RPC error all deny the token.

        #2325 MARKET-ESCROW-ALIAS-1: the escrow key is resolved BEFORE the
        escrowed fast-path because ``payment.status == "escrowed"`` only ever
        proved the escrow keyed by ``job.id`` — for an ``escrow_job_id``
        alias record that is the wrong escrow, so alias jobs always take the
        live verify below. And the key must be exclusively claimed by this
        job (``_escrow_key_claimed_by_this_job``): the on-chain record
        carries no market-job reference and every compared field is
        caller-supplied, so uniqueness is the only binding this layer can
        enforce against one escrow authorizing unlimited tokens.
        """
        if payment is None:
            return False
        # #2608: the shop gate must refuse a token whose locked amount is
        # below the offer's listed minimum — same floor as creation and
        # escrow verification.
        floor = await self._offer_price_floor(job)
        if floor is not None and payment.amount < floor:
            return False
        escrow_key = resolve_escrow_key(job)
        if not await self._escrow_key_claimed_by_this_job(job, escrow_key):
            return False
        # #5165: no escrowed fast-path for direct-keyed jobs. Pre-fix the
        # escrowed write needed no real ownership proof, so rows armed by
        # the copy-attack before this fix deployed would otherwise keep
        # shop access forever — re-proving at access time is the only way
        # to evict them, and the temporal leg catches exactly their shape
        # (the copy job postdates the victim's lock). Honest rows pass the
        # proof trivially — the job necessarily predates its own lock —
        # and pay the same handful of local node reads alias rows always
        # paid. The live verify below is also strictly more correct: a
        # job-active payment whose escrow is no longer locked has no
        # business serving shop access.
        try:
            escrow = await self._rpc_client.verify_escrow(escrow_key)
        # unverifiable escrow must deny, not 500
        except Exception as e:  # noqa: BLE001
            logger.warning("Access-token escrow check failed for job %s: %s", job.id, e)
            return False
        if not escrow:
            return False
        expectation = await self._escrow_provider_expectation(job)
        if expectation is None:
            return False
        expected_provider, provider_required = expectation
        if not self._locked_escrow_matches(
            escrow,
            job,
            payment,
            provider_address=expected_provider,
            provider_required=provider_required,
        ):
            return False
        if (job.payload or {}).get("escrow_job_id") and not await self._alias_lock_binds_market_job(escrow, job):
            return False
        # #5165: shop access on a direct-keyed escrow needs the same
        # ownership proof as everywhere else — pre-fix a stranger copied
        # the public terms and read shop access off the victim's payment.
        if resolve_escrow_key(job) == job.id and not await direct_lock_ownership_proven(self._rpc_client, escrow, job):
            return False
        return True

    async def _alias_lock_binds_market_job(self, escrow: dict, job: MarketJob) -> bool:
        """#2326: the escrow's signed ESCROW_LOCK tx must name this market job.

        ``ai submit``/``ai pay`` embed ``market_job_id`` in the lock payload
        when the escrow backs a market alias claim, so the on-chain record —
        not caller-supplied job fields — decides which market job an escrow
        may authorize. Escrows locked before the field existed carry no
        binding and fail closed: their in-flight alias tokens expire with the
        job TTL.
        """
        return await alias_lock_binds_market_job(self._rpc_client, escrow, job)

    async def _escrow_key_claimed_by_this_job(self, job: MarketJob, escrow_key: str) -> bool:
        """#2325 MARKET-ESCROW-ALIAS-1: is ``job`` the earliest active claimant of ``escrow_key``?

        The on-chain escrow record carries no market-job reference — its
        ``job_id`` IS the lookup key — so the market layer cannot prove a
        declared ``payload["escrow_job_id"]`` (or a caller-chosen job id that
        names a foreign escrow) belongs to this job: every field the escrow
        check compares (amount, buyer, provider) is caller-supplied at
        ``POST /v1/market/jobs``. One locked escrow could therefore authorize
        unlimited shop tokens. The enforceable binding in this layer is
        uniqueness: one locked escrow may back at most one live market-job
        token. A job claims a key by id (the ``aitbc market run`` convention
        keys the escrow by the market job id itself) or by
        ``payload["escrow_job_id"]`` (the ``ai submit`` coordinator-escrow
        binding). Among active claimants the earliest-created wins, so a
        later alias never mints a second token off the same escrow and
        registering an alias cannot strip the legitimate job's token; when
        the winner's job expires the key is released for the next claimant,
        bounding any squatting alias by its own TTL.
        """
        # #2326 MARKET-ESCROW-SQUAT-1: expired-but-unswept jobs and unpaid
        # jobs cannot hold an escrow claim — a year-2100 expires_at or a
        # zero-amount registration used to squat a key indefinitely and
        # deny the legitimate claimant its token.
        return await escrow_key_claimed_by_job(self.session, job, escrow_key)

    def _locked_escrow_matches(
        self,
        escrow: dict,
        job: MarketJob,
        payment: MarketJobPayment,
        *,
        provider_address: Any,
        provider_required: bool,
    ) -> bool:
        """Bool form of ``_require_locked_escrow``'s checks for the token path.

        Same locked-state whitelist, amount and party binding — but a mismatch
        denies the token (False) instead of raising, since this runs inside a
        read-only verify endpoint. Delegates to the shared
        ``locked_escrow_matches`` so the sweeper's pending-payment adoption
        (#2348) applies identical rules. #4458: ``provider_address`` /
        ``provider_required`` carry the offer-bound expectation resolved by
        ``_escrow_provider_expectation`` — never the raw job column.
        """
        if not locked_escrow_matches(
            escrow,
            amount=payment.amount,
            buyer_address=job.buyer_address,
            provider_address=provider_address,
            provider_required=provider_required,
        ):
            return False
        # #2326 MARKET-ESCROW-SQUAT-1: an escrow_job_id alias claim must name
        # its buyer. Every compared field is caller-supplied at creation, so
        # an omitted buyer_address used to skip the party check entirely
        # while a squatter pointed a self-declared job at a victim's locked
        # escrow with copied public terms. The shared proof skips absent
        # fields, so alias claims re-check buyer presence+match here.
        if (job.payload or {}).get("escrow_job_id"):
            actual = escrow.get("buyer")
            expected = job.buyer_address
            if not expected or not actual or not self._addresses_match(actual, expected):
                return False
        return True

    async def confirm_market_job_pin(
        self,
        job_id: str,
        size: int | None = None,
        pin_tx_hash: str | None = None,
        provider_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Confirm a job has been pinned.

        #1922: only ``provider_confirmed=True`` — which the route accepts
        solely with the provider's wallet signature bound to the job's CID
        and reported size — records delivery evidence (``pinned``,
        ``provider_confirmed``) and CASes QUEUED -> RUNNING. Unsigned calls
        are informational: they record ``size``/``pin_tx_hash`` and may flip
        a pending payment to escrowed on verified on-chain proof, but they
        never move the job to RUNNING, so they cannot authorize release.
        """
        try:
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")

            if job.state not in {"QUEUED", "RUNNING"}:
                return self._job_to_dict(job)

            payment = None
            if job.payment_id:
                payment = await self.session.get(MarketJobPayment, job.payment_id)
            # #1564: pending->escrowed is a settlement claim — it requires the
            # escrow to exist on-chain with matching amount and parties. The
            # check runs before any mutation so a failed proof leaves the job
            # untouched and the provider can retry once the lock lands.
            if payment is not None and payment.status == "pending":
                await self._require_locked_escrow(job, payment)

            # payload is a plain JSON column: reassign, don't mutate in place,
            # or SQLAlchemy never sees the change and the update is dropped.
            payload = self._pin_payload(job, size, pin_tx_hash, provider_confirmed)

            await self._prepare_rental_token_write(job, payload, provider_confirmed)

            now = datetime.now(UTC).replace(tzinfo=None)

            # #1790: pending->escrowed is a CAS — rowcount decides, and the
            # proof above already ran so a lost race cannot skip it. This
            # flip is settlement bookkeeping backed by the on-chain escrow
            # proof, not delivery evidence: it runs for unsigned reports too
            # so an expired job's escrowed payment can still refund (#1922).
            payment_flipped = False
            if payment is not None and payment.status == "pending":
                payment_flipped = await self._cas_payment_status(
                    payment.id, "pending", {"status": "escrowed", "escrowed_at": now, "updated_at": now}
                )

            # #1790: CAS the lifecycle write. Only the signed provider
            # attestation (``provider_confirmed``, verified at the route)
            # transitions QUEUED -> RUNNING — RUNNING is the release gate's
            # delivery proof, so an unsigned size/pin_tx_hash report must
            # never mint it (#1922). Unsigned calls still reassign payload
            # (recording the reported size/hash) and keep the current state.
            # A concurrent cancel that committed first yields rowcount 0 —
            # roll back (reverting the payment flip) and return the state
            # that actually won instead of overwriting it.
            job_values: dict[str, Any] = {
                "payload": payload,
                "payment_status": "escrowed" if payment_flipped else job.payment_status,
                "updated_at": now,
            }
            if provider_confirmed:
                job_values["state"] = "RUNNING"
            claim = await self.session.execute(
                update(MarketJob)
                .where(col(MarketJob.id) == job_id, col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
                .values(**job_values)
                .execution_options(synchronize_session=False)
            )
            if getattr(claim, "rowcount", 0) != 1:
                await self.session.rollback()
                job = await self.session.get(MarketJob, job_id)
                return self._job_to_dict(job) if job else {}

            # #5168: the signed attestation itself puts the rental on the
            # token rail. Pre-fix only the manual `market provider-pin` CLI
            # registered the IpfsRentalToken — a rental confirmed by the
            # provider's automatic worker (or any future caller of this
            # attestation) had no token, so the job sweeper treated it as
            # unfinished at expiry and refunded the buyer although it was
            # delivered. The attestation is provider-signed delivery proof
            # — the same authority the registration signature gate proves —
            # so the market mints the token here, atomically with the
            # confirmation: either both land or neither does.
            if provider_confirmed and job.service_type == "ipfs":
                await self._synthesize_ipfs_rental_token(job, payload)

            await self.session.commit()
            await self.session.refresh(job)

            return self._job_to_dict(job)
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in confirm_market_job_pin: %s: %s", type(e).__name__, e)
            raise

    async def _prepare_rental_token_write(self, job: MarketJob, payload: dict[str, Any], provider_confirmed: bool) -> None:
        """#5168: both pre-CAS token-write steps behind one branch — the
        synthesis path is ipfs-only and attestation-only, everything else
        returns immediately."""
        if not (provider_confirmed and job.service_type == "ipfs"):
            return
        self._ensure_rental_access_credentials(job, payload, provider_confirmed)
        await self._resolve_rental_token_key_collision(job, payload)

    @staticmethod
    def _ensure_rental_access_credentials(job: MarketJob, payload: dict[str, Any], provider_confirmed: bool) -> None:
        """#5168: a rental the buyer CLI never wrote credentials for still
        needs a pair so the synthesized token can exist — the generated
        values ride the same CAS write and stay readable in the payload for
        the buyer, exactly like the CLI-written ones."""
        if not (provider_confirmed and job.service_type == "ipfs") or payload.get("access_key"):
            return
        import secrets as _secrets

        payload["access_key"] = _secrets.token_urlsafe(16)
        payload["access_secret"] = _secrets.token_urlsafe(32)

    async def _resolve_rental_token_key_collision(self, job: MarketJob, payload: dict[str, Any]) -> None:
        """#5168: an access_key collision must not roll the confirmation
        back. The key is payload-visible, so a copy into another rental's
        payload would otherwise let a first-confirmer block this job's
        delivery attestation on the insert constraint. A colliding key is
        compromised-by-copy — replace it with a fresh server-generated pair
        BEFORE the CAS write so the buyer reads the working values back;
        settlement correctness is preserved, only the copied key's access
        path degrades."""
        from sqlalchemy import select

        from ...domain.market import IpfsRentalToken

        claimed_key = payload.get("access_key")
        if not claimed_key:
            return
        clash_row = (
            await self.session.execute(
                select(IpfsRentalToken).where(col(IpfsRentalToken.access_key) == str(claimed_key)).limit(1)
            )
        ).scalar_one_or_none()
        if clash_row is None or str(clash_row.rental_id or "") == str(job.id):
            # No collision — or the key belongs to this rental's own token
            # (a re-confirmation): both are the clean idempotent shape.
            return
        import secrets as _secrets

        payload["access_key"] = _secrets.token_urlsafe(16)
        payload["access_secret"] = _secrets.token_urlsafe(32)
        logger.warning("ipfs rental token synthesis: access_key collision on job %s — regenerated server-side", job.id)

    async def _synthesize_ipfs_rental_token(self, job: MarketJob, payload: dict[str, Any]) -> None:
        """#5168: mint the IpfsRentalToken a confirmed rental settles through.

        Coverage and settlement read only job-authoritative fields
        (``rental_id``, parties, CID, settlement clock); access credentials
        come from the payload — buyer-written by the purchase CLI or
        generated server-side in ``confirm_market_job_pin`` just above.
        Idempotent: any token already covering this rental (a manual
        registration that beat the confirmation) stays authoritative.
        """
        from sqlalchemy import select

        from ...domain.market import IpfsRentalToken

        existing = await self.session.execute(
            select(IpfsRentalToken).where(col(IpfsRentalToken.rental_id) == str(job.id)).limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            return

        data: dict[str, Any] = {
            "access_key": payload.get("access_key"),
            "access_secret": payload.get("access_secret"),
            "rental_id": str(job.id),
            "offer_id": job.offer_id,
            "ipfs_api": payload.get("ipfs_api"),
            "public_endpoint": payload.get("public_endpoint"),
            "disk_quota_mb": (job.constraints or {}).get("disk_quota_mb"),
            "size": payload.get("size"),
            "pinned": True,
        }
        # The stored URLs are fetched by the access path — the registration
        # route refuses SSRF-shaped values outright, but here an invalid one
        # must not fail the delivery attestation: settlement does not read
        # them, so drop-and-log keeps the rental settleable while the access
        # path simply has no endpoint to serve.
        from aitbc.network.url_safety import validate_fleet_outbound_url

        for url_field in ("ipfs_api", "public_endpoint"):
            raw = data.get(url_field)
            if raw:
                try:
                    validate_fleet_outbound_url(str(raw))
                except ValueError:
                    logger.warning("ipfs rental token synthesis: dropping invalid %s on job %s", url_field, job.id)
                    data[url_field] = None

        access_key, writable = self._normalize_ipfs_token_data(data)
        self._bind_ipfs_token_to_job(writable, job)
        now = datetime.now(UTC).replace(tzinfo=None)
        writable["expires_at"] = job.expires_at or (now + timedelta(days=7))
        writable["pinned"] = True
        token = IpfsRentalToken(**writable)
        token.created_at = now
        token.updated_at = now
        self.session.add(token)
        logger.info("Synthesized IPFS rental token %s for confirmed job %s", access_key, job.id)

    async def report_market_job_pin_error(self, job_id: str, cid: str, error: str) -> dict[str, Any]:
        """Record the provider's delivery-plane failure and escrow recovery state.

        #2968: a persistent pin failure is the provider payee's signed
        non-delivery evidence. It can only move escrow back to the buyer, so
        the job fails closed: public ``error`` is set and an escrowed payment
        becomes refund_pending for the normal market refund sweep.
        """
        job = await self.session.get(MarketJob, job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")
        if job.state not in {"QUEUED", "RUNNING"}:
            return self._job_to_dict(job)
        job_cid = str((job.payload or {}).get("cid") or "")
        if cid != job_cid:
            raise ValueError("pin error cid does not match this job")
        now = datetime.now(UTC).replace(tzinfo=None)
        payload = dict(job.payload or {})
        if payload.get("provider_confirmed"):
            # A late/stale failure report must not contradict the signed
            # delivery attestation even when it races the confirm write.
            return self._job_to_dict(job)
        payload["delivery_error"] = error[:500]
        payload["delivery_error_at"] = now.isoformat()
        payment_flipped = False
        if job.payment_id:
            payment_flipped = await self._cas_payment_status(
                job.payment_id, "escrowed", {"status": "refund_pending", "updated_at": now}
            )
        claim = await self.session.execute(
            update(MarketJob)
            .where(
                col(MarketJob.id) == job_id,
                col(MarketJob.state).in_({"QUEUED", "RUNNING"}),
                # Re-checked by the database when this UPDATE wins the row:
                # a concurrent provider confirmation that committed after
                # our stale read above must make this CAS lose rather than
                # be overwritten by the failure report.
                col(MarketJob.payload)["provider_confirmed"].as_boolean().is_not(True),
            )
            .values(
                state="FAILED",
                payload=payload,
                error=error[:500],
                payment_status="refund_pending" if payment_flipped else job.payment_status,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            await self.session.rollback()
            job = await self.session.get(MarketJob, job_id)
            return self._job_to_dict(job) if job else {}
        await self.session.commit()
        await self.session.refresh(job)
        return self._job_to_dict(job)

    async def _require_confirmed_settle_tx(self, tx_hash: str, job: MarketJob, expected_type: str) -> dict[str, Any]:
        """Refuse a caller-supplied settle hash that is not THIS job's escrow settlement.

        A caller-supplied hash is evidence, not authority: verify it on-chain
        like complete_bid does before trusting the state flip (#814), and bind
        it to this job — any confirmed transaction used to count (#1564). The
        chain escrow is keyed by the market job id (``/rpc/escrow/{job_id}``),
        so the sealed tx must be an ``expected_type`` transaction whose payload
        ``job_id`` is this job's id.

        #1584 extends the binding to the parties: the payload's
        ``buyer_escrow_addr``/``provider_escrow_addr`` must match the job's
        recorded addresses when present, and the tx recipient must be the
        escrow payee (provider on release, buyer on refund). Returns the
        verified tx so callers can derive settlement amounts from the
        on-chain ``value`` instead of trusting caller-supplied figures.
        """
        chain_id = settings.default_chain_id or resolve_chain_id()
        tx = await self._rpc_client.get_transaction(tx_hash, chain_id=chain_id)
        if not tx or tx.get("status") != "confirmed":
            raise ValueError(f"Supplied tx_hash {tx_hash} is not a confirmed on-chain transaction")
        tx_type = tx.get("type") or tx.get("transaction_type")
        if tx_type != expected_type:
            raise ValueError(f"Transaction {tx_hash} is type {tx_type!r}, not {expected_type}")
        payload = tx.get("payload") or {}
        # #2851: the on-chain escrow's job_id IS the escrow key — the
        # ``escrow_job_id`` alias for alias-bound jobs, job.id otherwise.
        escrow_key = resolve_escrow_key(job)
        if payload.get("job_id") != escrow_key:
            raise ValueError(f"Transaction {tx_hash} is not bound to escrow {escrow_key} for job {job.id}")

        is_release = expected_type == "ESCROW_RELEASE"
        payee_field = "provider_escrow_addr" if is_release else "buyer_escrow_addr"
        counterparty_field = "buyer_escrow_addr" if is_release else "provider_escrow_addr"
        # #4458: the provider side of the settle binding is the offer's
        # provider for offer-bound jobs — job.provider_address is
        # caller-writable and cannot name the escrow payee. #4465: an
        # ambiguous/failed authority lookup denies the settle proof.
        expectation = await self._escrow_provider_expectation(job)
        if expectation is None:
            raise ValueError(f"Offer provider authority for job {job.id} is ambiguous — settle proof denied")
        provider_party, _ = expectation
        job_payee = provider_party if is_release else job.buyer_address
        job_counterparty = job.buyer_address if is_release else provider_party
        expected_payee = self._canonical_address(str(job_payee or ""))
        expected_counterparty = self._canonical_address(str(job_counterparty or ""))
        payload_payee = payload.get(payee_field)
        payload_counterparty = payload.get(counterparty_field)
        if expected_payee and payload_payee and self._canonical_address(str(payload_payee)) != expected_payee:
            raise ValueError(f"Transaction {tx_hash} payload {payee_field} does not match job {job.id} payee {expected_payee}")
        if (
            expected_counterparty
            and payload_counterparty
            and self._canonical_address(str(payload_counterparty)) != expected_counterparty
        ):
            raise ValueError(
                f"Transaction {tx_hash} payload {counterparty_field} does not match job {job.id} counterparty {expected_counterparty}"
            )
        # The sealed row spells it `recipient`; a mempool-shaped dict uses `to`.
        tx_recipient = self._canonical_address(str(tx.get("recipient") or tx.get("to") or ""))
        effective_payee = self._canonical_address(str(payload_payee)) if payload_payee else expected_payee
        if effective_payee and tx_recipient and tx_recipient != effective_payee:
            raise ValueError(
                f"Transaction {tx_hash} pays {tx_recipient}, not the escrow payee {effective_payee} for job {job.id}"
            )
        return tx

    @staticmethod
    def _settled_amount_ait(tx: dict[str, Any]) -> Decimal | None:
        """AIT value a verified settle tx moved, from its on-chain ``value``.

        The sealed row spells it ``value``; a mempool-shaped dict uses
        ``amount``. Returns None when the tx carries no readable amount —
        callers then leave the settlement amount unset rather than storing a
        caller-supplied figure (#1584).
        """
        raw = tx.get("value", tx.get("amount"))
        if raw is None:
            return None
        try:
            return units_to_ait(int(raw))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _refuse_under_settled(tx_hash: str, settled: Decimal | None, floor: Decimal | None, kind: str) -> None:
        """#2858: a verified settle tx must cover the settlement floor.

        Recording a partial settle strands the remainder locked in escrow —
        the job flips terminal while funds stay behind. ``settled``/``floor``
        are AIT Decimals; either being None means the check cannot run
        (unreadable tx value or no payment row) and is skipped."""
        if settled is None or floor is None or settled >= floor:
            return
        raise ValueError(f"Transaction {tx_hash} settles {settled} AIT, below the {floor} AIT {kind} floor for this escrow")

    def _guard_release_settlement(
        self, job: MarketJob, payment: MarketJobPayment | None, job_id: str
    ) -> dict[str, Any] | None:
        """#1564 release state guards.

        Only an escrowed payment on a job that is not already
        refunded/cancelled/failed may be released. An already-released pair
        replays idempotently (returns the job dict); anything else raises.
        """
        if payment is None or payment.status not in {"escrowed", "released"}:
            raise ValueError(f"Job {job_id} has no escrowed payment to release")
        if payment.status == "released" and job.state == "RELEASED":
            return self._job_to_dict(job)
        # #1835 F1: an open dispute freezes settlement on every path, not
        # just the sweeper — the chain escrow has no dispute concept, so
        # without this check a dispute-then-release call pays out anyway.
        if job.disputed_at is not None and job.dispute_cleared_at is None:
            raise ValueError(f"Cannot release escrow for job {job_id}: an open dispute freezes settlement")
        if job.state in {"CANCELED", "FAILED", "REFUNDED"}:
            raise ValueError(f"Cannot release escrow for job {job_id} in state {job.state}")
        # Release pays the provider for delivered work. Legitimate callers
        # reach it from RUNNING (pin-confirm is the delivery proof for IPFS
        # rentals) or COMPLETED; QUEUED has no delivery at all and EXPIRED is
        # owned by the refund path — releasing there would race the buyer's
        # refund and could pay the provider for undelivered work (#v11 item
        # 10 residual).
        if job.state not in {"RUNNING", "COMPLETED"}:
            raise ValueError(
                f"Cannot release escrow for job {job_id} in state {job.state}; only RUNNING/COMPLETED jobs release"
            )
        # #1922: RUNNING is only minted by the signed provider pin-confirm,
        # but rows that reached RUNNING before this gate existed may carry
        # no attestation — unsigned pin-confirm used to CAS them there.
        # Fail closed: a RUNNING job without ``provider_confirmed`` in its
        # payload has no verified pin evidence and must not release (it
        # expires into the refund path instead). COMPLETED is exempt: no
        # pin-confirm path sets it, so it is outside this threat model.
        if job.state == "RUNNING" and not (job.payload or {}).get("provider_confirmed"):
            raise ValueError(f"Cannot release escrow for job {job_id}: RUNNING without a provider pin attestation (#1922)")
        return None

    def _guard_refund_settlement(self, job: MarketJob, payment: MarketJobPayment | None, job_id: str) -> dict[str, Any] | None:
        """#1564 refund state guards.

        Refund only escrowed (or already refund-pending) payments, never a
        released one, and never a job that is still queued/running unless
        cancel already flagged the payment refund_pending. An
        already-refunded pair replays idempotently (returns the job dict).
        """
        if payment is None or payment.status not in {"escrowed", "refund_pending", "refunded"}:
            raise ValueError(f"Job {job_id} has no refundable escrowed payment")
        if payment.status == "refunded" and job.state == "REFUNDED":
            return self._job_to_dict(job)
        # #1835 F1: same freeze as release — an open dispute blocks refund.
        if job.disputed_at is not None and job.dispute_cleared_at is None:
            raise ValueError(f"Cannot refund escrow for job {job_id}: an open dispute freezes settlement")
        # #2609: provider-attested delivery ends buyer-initiated refund —
        # resolution is dispute or expiry. A cleared dispute means the
        # operator already adjudicated; EXPIRED/FAILED stay refundable as
        # the expiry/failure paths.
        if (
            (job.payload or {}).get("provider_confirmed")
            and job.dispute_cleared_at is None
            and job.state not in {"EXPIRED", "FAILED"}
        ):
            raise ValueError(f"Cannot refund escrow for job {job_id}: provider confirmed delivery; dispute or expiry only")
        # #2852: COMPLETED refuses only while the payment still awaits
        # provider release ('escrowed'). A 'refund_pending' payment on a
        # COMPLETED job is an operator adjudication
        # (resolve_market_job_dispute resolution='buyer') — the buyer must
        # be payable after a cleared dispute.
        if (
            payment.status == "released"
            or job.state == "RELEASED"
            or (job.state == "COMPLETED" and payment.status == "escrowed")
        ):
            raise ValueError(f"Cannot refund escrow for job {job_id}: payment already released")
        if job.state in {"QUEUED", "RUNNING"} and payment.status != "refund_pending":
            raise ValueError(f"Cannot refund escrow for job {job_id} in state {job.state}; cancel it first")
        return None

    async def _fire_release_escrow(self, escrow_key: str, billed: Any) -> dict[str, Any] | None:
        """Fire the chain release call. A 425 'lock not yet sealed' answer is
        a routine timing condition, not a server fault — surface it as a
        retryable domain error so the route can answer 425 + Retry-After
        instead of an unhandled 500 (PLAY-MKT-RELEASE-425-AS-500-1)."""
        try:
            if billed is not None:
                return await self._rpc_client.release_escrow(escrow_key, {"amount": str(billed)})
            return await self._rpc_client.release_escrow(escrow_key)
        except httpx.HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 425:
                raise _release_not_yet_sealed(e) from e
            raise

    async def release_market_job_payment(self, job_id: str, release_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Release the escrow for a completed market job."""
        try:
            release_data = release_data or {}
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")

            payment: MarketJobPayment | None = None
            if job.payment_id:
                payment = await self.session.get(MarketJobPayment, job.payment_id)
            # #2855: scalar snapshot — the CAS-loss rollback expires the ORM
            # objects, so the reconcile below cannot re-read payment.id.
            payment_id = payment.id if payment is not None else None

            replay = self._guard_release_settlement(job, payment, job_id)
            if replay is not None:
                return replay

            tx_hash = release_data.get("tx_hash")
            released_amount = release_data.get("released_amount")
            if tx_hash:
                tx = await self._require_confirmed_settle_tx(tx_hash, job, "ESCROW_RELEASE")
                # The caller's released_amount is a claim, not evidence: store
                # the amount the verified transaction actually moved (#1584).
                settled = self._settled_amount_ait(tx)
                # #2858: refuse under-settlement — the floor is the attested
                # billed amount when provider billing priced the job (partial
                # release is legitimate there), else the full lock.
                from .billing import attested_release_amount

                floor = await attested_release_amount(self.session, job, payment)
                if floor is None and payment is not None:
                    floor = payment.amount
                self._refuse_under_settled(tx_hash, settled, floor, "release")
                released_amount = settled
            else:
                # #2851: settle under the escrow's real key — an
                # ``escrow_job_id`` alias (#2737) names the on-chain id when
                # it differs from the market job id. The escrowed payment
                # status is the binding proof (written only after the alias
                # claim + lock binding verified at flip time).
                escrow_key = resolve_escrow_key(job)
                # #2365: a job with provider-attested billing releases the
                # priced actual, not the locked estimate; the node's change
                # pass refunds the unbilled remainder. No attestation ->
                # full-lock release exactly as before.
                from .billing import attested_release_amount

                billed = await attested_release_amount(self.session, job, payment)
                result = await self._fire_release_escrow(escrow_key, billed)
                result = _require_successful_release(result, job_id)
                tx_hash = result.get("tx_hash") or None
                released_amount = result.get("released_amount")

            now = datetime.now(UTC).replace(tzinfo=None)
            # #1835 F2: terminal writes are CAS via _cas_settle_terminal —
            # RUNNING/COMPLETED + no-open-dispute in WHERE is the swap; a
            # concurrent cancel/dispute that committed during the RPC
            # window wins and its state is reported instead.
            lost = await self._cas_settle_terminal(
                job_id,
                allowed_states={"RUNNING", "COMPLETED"},
                job_values={
                    "state": "RELEASED",
                    "payment_status": "released",
                    "tx_hash": tx_hash,
                    "completed_at": now,
                    "updated_at": now,
                },
                payment=payment,
                payment_from_statuses="escrowed",
                payment_values=self._settle_payment_values(
                    status="released",
                    tx_hash=tx_hash,
                    amount=released_amount,
                    now=now,
                    amount_field="released_amount",
                    hash_field="transaction_hash",
                    ts_field="released_at",
                ),
            )
            if lost is not None:
                # #2855: the release already settled on-chain — record that
                # truth on the payment row so the sweeper cannot refund the
                # same escrow while the job-state verdict catches up.
                await self._reconcile_settled_payment(
                    payment_id,
                    job_id,
                    status="released",
                    tx_hash=tx_hash,
                    amount=released_amount,
                    now=now,
                    amount_field="released_amount",
                    hash_field="transaction_hash",
                    ts_field="released_at",
                )
                return lost

            await self.session.commit()
            await self.session.refresh(job)

            return self._job_to_dict(job)
        except EscrowReleaseInflight:
            # #4491: not an error — the leg is admitted and sealing; the
            # endpoint answers 202. Roll back the unwritten settle attempt
            # quietly instead of error-logging a routine timing state.
            await self.session.rollback()
            raise
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in release_market_job_payment: %s: %s", type(e).__name__, e)
            raise

    async def _obtain_refund_verdict(
        self,
        job: MarketJob,
        payment: MarketJobPayment | None,
        job_id: str,
        refund_data: dict[str, Any],
    ) -> tuple[Any, Any]:
        """The chain refund verdict: (tx_hash, refunded_amount).

        Either the caller supplies a tx_hash to a confirmed settle tx — the
        on-chain value is authoritative, never the caller-supplied figure
        (#1584) — or the refund is fired through the RPC client here. A
        truthful inflight answer raises EscrowRefundInflight (#5110): the
        endpoint answers 202 exactly like the release twin (#4491) and
        nothing is marked on an unsealed leg.
        """
        # The caller-supplied refunded_amount is never read: the on-chain
        # value is authoritative (#1584).
        tx_hash = refund_data.get("tx_hash")
        if tx_hash:
            tx = await self._require_confirmed_settle_tx(tx_hash, job, "ESCROW_REFUND")
            settled = self._settled_amount_ait(tx)
            # #2858: a refund must return the full lock — anything less
            # strands the remainder behind a terminal job.
            self._refuse_under_settled(tx_hash, settled, payment.amount if payment is not None else None, "refund")
            return tx_hash, settled
        # Same alias-aware key as release (#2851).
        escrow_key = resolve_escrow_key(job)
        result = await self._rpc_client.refund_escrow(escrow_key)
        if result is not None and result.get("inflight") and not result.get("success"):
            raise EscrowRefundInflight(job_id, result)
        if not (result and result.get("success")):
            raise ValueError(f"Escrow refund failed for job {job_id}: {result}")
        # #3976: the chain keys the refund leg ``refund_tx_hash``.
        return result.get("refund_tx_hash") or result.get("tx_hash") or None, result.get("refunded_amount")

    async def refund_market_job_payment(
        self, job_id: str, reason: str = "", refund_data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Refund the escrow for a failed or canceled market job."""
        try:
            refund_data = refund_data or {}
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")

            payment: MarketJobPayment | None = None
            if job.payment_id:
                payment = await self.session.get(MarketJobPayment, job.payment_id)
            # #2855: scalar snapshot — see release_market_job_payment.
            payment_id = payment.id if payment is not None else None

            replay = self._guard_refund_settlement(job, payment, job_id)
            if replay is not None:
                return replay

            tx_hash, refunded_amount = await self._obtain_refund_verdict(job, payment, job_id, refund_data)

            now = datetime.now(UTC).replace(tzinfo=None)
            # #1835 F2: same CAS treatment as release — the refundable state
            # set mirrors _guard_refund_settlement, plus the no-open-dispute
            # predicate so a dispute landing mid-RPC also loses.
            job_values: dict[str, Any] = {
                "state": "REFUNDED",
                "payment_status": "refunded",
                "refund_tx_hash": tx_hash,
                "updated_at": now,
            }
            if reason:
                job_values["receipt"] = {"reason": reason}
            lost = await self._cas_settle_terminal(
                job_id,
                allowed_states=self._refundable_job_states(payment),
                job_values=job_values,
                payment=payment,
                payment_from_statuses=frozenset({"escrowed", "refund_pending"}),
                payment_values=self._settle_payment_values(
                    status="refunded",
                    tx_hash=tx_hash,
                    amount=refunded_amount,
                    now=now,
                    amount_field="refunded_amount",
                    hash_field="refund_transaction_hash",
                    ts_field="refunded_at",
                ),
            )
            if lost is not None:
                # #2855: same reconcile for refund — the on-chain refund
                # must not leave the payment refundable to a later release.
                await self._reconcile_settled_payment(
                    payment_id,
                    job_id,
                    status="refunded",
                    tx_hash=tx_hash,
                    amount=refunded_amount,
                    now=now,
                    amount_field="refunded_amount",
                    hash_field="refund_transaction_hash",
                    ts_field="refunded_at",
                )
                return lost

            await self.session.commit()
            await self.session.refresh(job)

            return self._job_to_dict(job)
        except EscrowRefundInflight:
            # Not a fault — a normal waiting state (#5110). Roll back any
            # partial settle write (there is none on this path, but the
            # session contract matches the generic handler) and re-raise
            # without the ERROR noise the generic handler would log.
            await self.session.rollback()
            raise
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in refund_market_job_payment: %s: %s", type(e).__name__, e)
            raise
