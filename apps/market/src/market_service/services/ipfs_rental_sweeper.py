"""Dedicated sweeper for IPFS rental escrow lifecycle.

This sweeper lives inside the market service so it has direct access to
``IpfsRentalToken`` records and their ``expires_at`` / ``status`` state. It does
not belong to the coordinator's generic ``StuckEscrowSweeper`` because IPFS
rentals are not ``Job``/``JobPayment`` rows; they are market rental tokens
with a separate lifecycle.

On each sweep the worker:

1. Finds active IPFS rental tokens whose ``expires_at`` has passed.
2. Marks the token as ``expired``.
3. If the bound market job carries the provider's signed delivery
   attestation (``payload.provider_confirmed``, #1922), releases the
   on-chain escrow to the provider; otherwise refunds the buyer. An open
   dispute freezes settlement entirely until it is cleared.
4. Records the resulting ``release_tx_hash`` or ``refund_tx_hash`` and updates
   the token status to ``released`` or ``refunded``.

All addresses are canonicalized to 0x EIP-55 before any blockchain RPC calls.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market import BlockchainRPCClient
from aitbc.utils.tx_status import tx_sealed_for_money

from ..config import settings
from ..domain.market import IpfsRentalToken, MarketJob, MarketJobPayment
from ..storage import get_session_context
from .market_service.shared import (
    alias_lock_binds_market_job,
    direct_lock_ownership_proven,
    escrow_addresses_match,
    escrow_key_claimed_by_job,
    resolve_escrow_key,
)

logger = get_logger(__name__)

# Expected failure surface for the escrow RPC probes below: HTTP/transport
# errors from the blockchain RPC client (httpx), its ValueError guards, and
# data-shape errors. RuntimeError covers abort-style raises; genuine
# BaseExceptions (incl. asyncio.CancelledError) still propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
)


class IpfsRentalSweeper:
    """Sweeper that drives IPFS rental escrow release/refund at expiration."""

    def __init__(
        self,
        interval_seconds: int | None = None,
        batch_size: int | None = None,
        refund_grace_seconds: int | None = None,
        settle_max_seconds: int | None = None,
        rpc_client: BlockchainRPCClient | None = None,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds or _env_int("IPFS_RENTAL_SWEEP_INTERVAL_SECONDS", 300)
        self.batch_size = batch_size or _env_int("IPFS_RENTAL_SWEEP_BATCH_SIZE", 50)
        self.settle_max_seconds = settle_max_seconds or _env_int("IPFS_RENTAL_SWEEP_SETTLE_MAX_SECONDS", 6 * 3600)
        # Extra grace after expires_at before we act, so a renewal/extension has
        # a small window to land without releasing/refunding the escrow.
        self.refund_grace_seconds = refund_grace_seconds or _env_int("IPFS_RENTAL_SWEEP_GRACE_SECONDS", 60)
        self._rpc_client = rpc_client or BlockchainRPCClient(
            rpc_url=settings.blockchain_rpc_url,
            api_key=settings.blockchain_rpc_api_key,
            settlement_api_key=settings.blockchain_rpc_settlement_api_key,
        )
        self._session_factory = session_factory or _default_session_factory
        self._task: asyncio.Task[Any] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """Start the background sweep loop."""
        if self._task is not None and not self._task.done():
            logger.warning("IpfsRentalSweeper is already running")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())
        logger.info("IpfsRentalSweeper started (interval=%ss, batch=%s)", self.interval_seconds, self.batch_size)

    async def stop(self) -> None:
        """Stop the background sweep loop."""
        self._stop_event.set()  # ratchet: unawaited-async
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            self._task = None
        logger.info("IpfsRentalSweeper stopped")

    async def _run(self) -> None:
        """Main loop; runs until ``stop`` is called."""
        while not self._stop_event.is_set():
            try:
                await self.sweep_once()
            except Exception:
                logger.exception("IpfsRentalSweeper iteration failed")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=float(self.interval_seconds),
                )
            except asyncio.TimeoutError:
                pass

    async def _settle_ownership_proven(self, session: AsyncSession, token: Any, job: Any, settle_key: str) -> bool:
        """#5165/#5166 composed: THE ownership decision point for any
        sweeper settle — the two gates are complementary branches of one
        question, "is this escrow proven to belong to this job". Direct
        keys (settle_key == job.id) are #5165's half, alias-resolved keys
        are #5166's; each helper no-ops on the other's shape.

        #5166: an alias-resolved settle key is a caller-written claim —
        payload["escrow_job_id"] is free text the job's creator writes,
        and nothing else on this rail checked it before settling. Before
        ANY settle call the job must prove the escrow is its own, by the
        same proof the job sweeper demands (_alias_adoption_proven):
        buyer match, the job's exclusive claim on the key, and the signed
        ESCROW_LOCK naming this market job. An unproven rental is left
        alone — never refunded, never released — and retried: the claim
        leg can legitimately heal when a competing claimant terminates,
        and the updated_at rotation keeps the row from pinning the queue.
        """
        if not await self._direct_key_settle_proven(token, job, settle_key):
            return False
        if job is not None and settle_key != str(job.id):
            if not await self._alias_settle_proven(session, job, settle_key):
                logger.warning(
                    "Rental %s: settle key %s is an unproven alias of job %s — "
                    "leaving the escrow alone (neither refund nor release) until ownership is proven",
                    token.access_key,
                    settle_key,
                    job.id,
                )
                return False
        return True

    async def _direct_key_settle_proven(self, token: Any, job: Any, settle_key: str) -> bool:
        """#5165: the direct-key half of the ownership class — a market job
        whose caller-chosen id names a foreign escrow must not settle it
        through the rental rail either. Pre-fix the escrow's provider
        (self-signed delivery attestation) and complete strangers alike
        collected or cancelled the victim's locked escrow this way. The
        proof is the same as the market rail's: the signed binding when
        the lock carries it, temporal ordering for older locks. Unproven
        rows are left alone and retried, mirroring the dispute freeze;
        an unreadable escrow row fails closed. (The alias half of the
        class is #5166 — the two gates are complementary branches of
        this same decision point.) Returns True when there is nothing to
        gate (alias/contract-keyed shapes) or when ownership is proven.
        """
        if job is None or token.escrow_contract_id or settle_key != str(job.id):
            return True
        escrow_row = None
        try:
            escrow_row = await self._rpc_client.verify_escrow(settle_key)
        except _OPS_ERRORS as e:
            logger.info("Direct-lock proof read for %s failed: %s — deferring", settle_key, e)
            return False
        if not escrow_row or not await direct_lock_ownership_proven(self._rpc_client, escrow_row, job):
            logger.warning(
                "Rental %s: escrow %s is not proven to belong to job %s — "
                "leaving it alone (neither refund nor release) until ownership is proven",
                token.access_key,
                settle_key,
                job.id,
            )
            return False
        return True

    async def sweep_once(self) -> tuple[int, int, int]:
        """Run a single sweep and return (expired, released, refunded) counts."""
        expired_count = 0
        released_count = 0
        refunded_count = 0

        now = datetime.now(UTC)
        # expires_at is a naive-UTC column (domain default_factory strips
        # tzinfo); bind a naive cutoff so the comparison does not depend on
        # dialect-specific tz coercion of an aware datetime (#1575).
        cutoff = (now - timedelta(seconds=self.refund_grace_seconds)).replace(tzinfo=None)

        async with self._session_factory() as session:
            stmt = (
                select(IpfsRentalToken)
                # 'expired' without a settlement hash is an unsettled escrow:
                # a token the last pass marked expired but could not release or
                # refund (e.g. a 425 'lock not sealed yet') must be retried, not
                # stranded — the sweep only ever finished with a tx_hash.
                .where(col(IpfsRentalToken.status).in_({"active", "expired", "refund_pending"}))
                .where(col(IpfsRentalToken.tx_hash).is_(None))
                .where(col(IpfsRentalToken.expires_at).is_not(None))
                .where(col(IpfsRentalToken.expires_at) < cutoff)
                .where((col(IpfsRentalToken.rental_id) != "") | (col(IpfsRentalToken.escrow_contract_id) != ""))
                # Least-recently-processed first: _process_token bumps
                # updated_at every pass, so a permanently-stuck token rotates
                # to the back of the queue and >batch_size stuck rows cannot
                # starve eligible ones behind a fixed limit.
                .order_by(col(IpfsRentalToken.updated_at).asc())
                .limit(self.batch_size)
            )
            result = await session.execute(stmt)
            tokens = list(result.scalars().all())

            for token in tokens:
                try:
                    released, refunded = await self._process_token(session, token)
                    if released:
                        released_count += 1
                    if refunded:
                        refunded_count += 1
                    if not released and not refunded:
                        # Still expired even if the RPC call failed; the next
                        # iteration will retry the release/refund.
                        expired_count += 1
                except Exception:
                    logger.exception("Failed to process IPFS rental token %s", token.access_key)
                    expired_count += 1

            await session.commit()

        logger.info(
            "IpfsRentalSweeper finished: expired=%s, released=%s, refunded=%s",
            expired_count,
            released_count,
            refunded_count,
        )
        return expired_count, released_count, refunded_count

    async def _process_token(self, session: AsyncSession, token: IpfsRentalToken) -> tuple[bool, bool]:
        """Expire a single token and release or refund its escrow.

        The default policy is release to the provider at normal expiration,
        but only on verified delivery evidence: the provider-signed pin
        attestation (``payload.provider_confirmed``) on the bound market
        job — the same proof ``active_rental_token_covers`` requires before
        exempting the job's payment from the refund pass (#2491). Without
        it (or without a resolvable job at all) the buyer is refunded: the
        token rail must never pay a provider that cannot prove delivery.
        ``status == "refund_pending"`` or ``pinned == False`` also force a
        refund. An open dispute freezes settlement until cleared (#1835 F1).
        """
        # Canonicalize addresses before touching any on-chain state.
        token.buyer_address = canonical_address(token.buyer_address or "")
        token.provider_address = canonical_address(token.provider_address or "")

        # Ownership binding (#815): settle the escrow id this token was paid
        # against — prefer escrow_contract_id over the free-form rental_id,
        # and refuse to act when they disagree (a rental_id pointing at a
        # foreign escrow is a steering row, not a rental).
        job_id = token.escrow_contract_id or token.rental_id
        if token.rental_id and token.escrow_contract_id and token.rental_id != token.escrow_contract_id:
            # #4561: the refusal is correct but the row must not stay scannable.
            # A mismatch is deterministic corruption (or a steering row) — no
            # pass can ever settle it, nothing heals it, and because this
            # return happened before the updated_at bump the row also pinned
            # the head of the least-recently-processed queue, warning every
            # interval forever. Terminal + loud instead: settlement_failed
            # moves no money (the refusal already guaranteed that) and the
            # error log is the operator signal to repair or write off the row.
            token.status = "settlement_failed"
            token.updated_at = datetime.now(UTC)
            logger.error(
                "Token %s terminal: rental_id %r disagrees with escrow_contract_id %r — "
                "a mismatched escrow can never settle; refusing automation, operator repair required",
                token.access_key,
                token.rental_id,
                token.escrow_contract_id,
            )
            return False, False
        # Capture the flag before the status flip below overwrites it.
        refund_flagged = token.status == "refund_pending"

        # #2850: resolve the bound market job for delivery evidence and the
        # dispute freeze. ``job_id`` is the on-chain escrow key — for
        # job-bound tokens it is the market job id (#2348/#2623).
        job = await session.get(MarketJob, str(job_id)) if job_id else None
        delivered = bool(job is not None and (job.payload or {}).get("provider_confirmed"))
        dispute_open = job is not None and job.disputed_at is not None and job.dispute_cleared_at is None

        # #5078: settle the key the escrow was actually locked under. On the
        # default `market host` path the escrow lives under the coordinator
        # job id and the market job claims it in payload["escrow_job_id"]
        # (#2737) — keying the settle on the market job id hits a 404
        # forever, the token never settles, and the job sweeper ends up
        # refunding the buyer for a delivered rental. An explicit
        # escrow_contract_id stays authoritative (#815 ownership binding);
        # only the derived path resolves through the job.
        settle_key = job_id
        if job is not None and not token.escrow_contract_id:
            settle_key = resolve_escrow_key(job)

        # #5079: an adjudicated payment state binds the rental rail. A
        # dispute resolved for the buyer leaves the payment refund_pending —
        # releasing to the provider here would override the adjudication.
        pay = None
        if job is not None and job.payment_id:
            pay = await session.get(MarketJobPayment, job.payment_id)
        adjudicated_refund = pay is not None and pay.status == "refund_pending"

        # Mark the rental as expired first so concurrent access-key checks stop.
        token.status = "expired"
        token.updated_at = datetime.now(UTC)

        if dispute_open:
            # Mirror the job sweeper's freeze: neither release nor refund
            # while a dispute is open — the token stays expired-but-unsettled
            # and the next pass re-checks. Deliberate freezes must not burn
            # the settle_max_seconds deferral bound.
            logger.info("Rental %s under open dispute; escrow settlement deferred", job_id)
            return False, False

        if not await self._settle_ownership_proven(session, token, job, settle_key):
            return False, False

        should_refund = refund_flagged or adjudicated_refund or not token.pinned or not delivered

        if should_refund:
            outcome = await self._refund_escrow(settle_key)
            if outcome is not None:
                tx_hash, verdict = outcome
                token.status = "refunded" if verdict == "refunded" else "released"
                token.tx_hash = tx_hash
                token.settle_deferral_first_at = None
                return verdict == "released", verdict == "refunded"
            await self._settle_deferred(token, settle_key, "refund")
            return False, False

        outcome = await self._release_escrow(settle_key)
        if outcome is not None:
            tx_hash, verdict = outcome
            token.status = "released" if verdict == "released" else "refunded"
            token.tx_hash = tx_hash
            token.settle_deferral_first_at = None
            return verdict == "released", verdict == "refunded"
        await self._settle_deferred(token, settle_key, "release")
        return False, False

    async def _alias_settle_proven(self, session: AsyncSession, job: MarketJob, settle_key: str) -> bool:
        """#5166: the job sweeper's alias-ownership proof, enforced on the
        rental rail before any settle call:

        1. the escrow row is readable and its buyer matches the job's buyer
           (the shared matcher skips no fields here — an absent buyer on
           either side cannot prove anything);
        2. the job holds the exclusive claim on the key among active
           claimants (earliest-created wins);
        3. the escrow's signed ESCROW_LOCK tx names this market job —
           caller-declared aliases are chain-verified or worthless.

        Every leg fails closed: an unreadable escrow row, a failed lock
        lookup, or an absent field all mean unproven — the row is retried
        next pass, never settled on doubt.
        """
        try:
            escrow = await self._rpc_client.verify_escrow(settle_key)
        except _OPS_ERRORS as e:
            logger.info("Alias proof for %s undecidable — escrow read failed: %s", settle_key, e)
            return False
        if not escrow:
            logger.info("Alias proof for %s undecidable — no escrow row", settle_key)
            return False
        actual = escrow.get("buyer")
        expected = job.buyer_address
        if not expected or not actual or not escrow_addresses_match(actual, expected):
            logger.warning(
                "Alias proof for %s failed: escrow buyer %r is not job %s buyer %r",
                settle_key,
                actual,
                job.id,
                expected,
            )
            return False
        if not await escrow_key_claimed_by_job(session, job, settle_key):
            logger.warning("Alias proof for %s failed: job %s does not hold the exclusive claim", settle_key, job.id)
            return False
        if not await alias_lock_binds_market_job(self._rpc_client, escrow, job):
            logger.warning(
                "Alias proof for %s failed: the signed ESCROW_LOCK does not name job %s",
                settle_key,
                job.id,
            )
            return False
        return True

    async def _settle_deferred(self, token: IpfsRentalToken, job_id: str, direction: str) -> None:
        """A settle that did not land defers, bounded by ``settle_max_seconds``.

        Same pattern as the job sweeper's 'not yet' handling: falsy answers
        (404, ``{success: false}``) and raised errors (425, 409, 5xx,
        transport) all mean 'try again next pass', so the first deferral
        stamps ``settle_deferral_first_at`` and the row stays in the sweep
        set. Past the bound the token goes terminal (``settlement_failed``)
        with an error log -- a row that never settles must not loop every
        interval forever.
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        if token.settle_deferral_first_at is None:
            token.settle_deferral_first_at = now
            logger.warning(
                "Escrow %s for rental %s deferred; retrying on next sweep",
                direction,
                job_id,
            )
            return
        # #4561 respin: terminalization requires PROVEN phantom evidence on
        # all three legs — no escrow row, no sealed ESCROW_LOCK in chain
        # history, no live matching lock in the buyer-scoped mempool. The
        # original fast-fail read the node's local escrow row alone: a
        # sealed lock can exist with the row absent (raw submission, node
        # DB rebuild), and a live lock in flight is invisible to it too —
        # either way 'impossible' was declared over real locked funds.
        if await self._phantom_proven(job_id, token.buyer_address):
            token.status = "settlement_failed"
            token.settle_deferral_first_at = None
            logger.error(
                "Escrow %s for rental %s impossible: no escrow row, no sealed or in-flight ESCROW_LOCK for job_id=%s; marking settlement_failed",
                direction,
                job_id,
                job_id,
            )
            return
        elapsed = (now - token.settle_deferral_first_at).total_seconds()
        if elapsed <= self.settle_max_seconds:
            logger.warning(
                "Escrow %s for rental %s still deferred after %.0fs",
                direction,
                job_id,
                elapsed,
            )
            return
        # #4561 respin: even past the bound, terminalizing is only honest
        # when the escrow provably never existed. A sealed lock, a live
        # mempool lock, or an inconclusive probe means funds may be locked
        # and a retry may still heal — the token stays non-terminal and
        # keeps scanning rather than hiding locked funds from every pass.
        if not await self._phantom_proven(job_id, token.buyer_address):
            logger.error(
                "Escrow %s for rental %s deferred %.0fs past the %ss bound but the escrow is not a "
                "proven phantom (locked funds may exist) — staying non-terminal",
                direction,
                job_id,
                elapsed,
                self.settle_max_seconds,
            )
            return
        token.status = "settlement_failed"
        token.settle_deferral_first_at = None
        logger.error(
            "Escrow %s for rental %s deferred %.0fs past the %ss bound and no escrow row, sealed or "
            "in-flight lock exists -- marking settlement_failed",
            direction,
            job_id,
            elapsed,
            self.settle_max_seconds,
        )

    async def _phantom_proven(self, job_id: str, buyer: str | None) -> bool:
        """True only when the escrow provably never existed — all three legs.

        #4561 respin: the node's local escrow row is API state, not chain
        truth — a sealed ESCROW_LOCK can exist with the row absent, and a
        lock live in mempool is invisible to both. Terminalizing on either
        declares funded escrow impossible, so every leg must positively
        answer empty: (1) no escrow row, (2) no sealed matching ESCROW_LOCK
        in chain history, (3) no live matching lock in the buyer-scoped
        mempool. find_pending_escrow_locks carries the #4553 fail-closed
        semantics — a truncated or metadata-less window raises, and any
        probe failure is unknown, never absence.
        """
        try:
            if await self._rpc_client.verify_escrow(job_id) is not None:
                return False
        except Exception as e:  # noqa: BLE001
            logger.warning("Escrow presence probe for %s failed: %s; phantom unproven", job_id, e)
            return False
        try:
            if await self._rpc_client.find_escrow_lock(job_id) is not None:
                return False
        except Exception as e:  # noqa: BLE001
            logger.warning("Sealed lock lookup for %s failed: %s; phantom unproven", job_id, e)
            return False
        if not buyer:
            logger.warning("Rental escrow key %s carries no buyer scope; mempool probe impossible, phantom unproven", job_id)
            return False
        try:
            if await self._rpc_client.find_pending_escrow_locks(job_id, buyer):
                return False
        except Exception as e:  # noqa: BLE001
            logger.info("Mempool lock probe for %s inconclusive: %s; phantom unproven", job_id, e)
            return False
        return True

    async def _release_escrow(self, job_id: str) -> tuple[str, str] | None:
        """Release escrow to the provider; returns ``(tx_hash, escrow state)``."""
        try:
            result = await self._rpc_client.release_escrow(job_id)
            if result and result.get("success"):
                tx_hash = result.get("tx_hash")
                if isinstance(tx_hash, str) and tx_hash:
                    return tx_hash, "released"
                return await self._adopt_sealed_verdict(job_id)
            if result and result.get("inflight"):
                # #4491: admitted-but-unsealed is not a failure — the next
                # pass re-drives and dedup adopts the same in-flight hash.
                logger.info("Escrow release for %s in flight (tx %s); re-driving next pass", job_id, result.get("tx_hash"))
            else:
                logger.warning("Escrow release for %s was not successful: %s", job_id, result)
        except _OPS_ERRORS as e:
            logger.error("Failed to release escrow %s: %s", job_id, e)
        return None

    async def _refund_escrow(self, job_id: str) -> tuple[str, str] | None:
        """Refund escrow to the buyer; returns ``(tx_hash, escrow state)``."""
        try:
            result = await self._rpc_client.refund_escrow(job_id)
            if result and result.get("success"):
                # #3976: the chain keys the refund leg ``refund_tx_hash``;
                # the extra verdict-adoption GET below only ran because
                # ``tx_hash`` was never present.
                tx_hash = result.get("refund_tx_hash") or result.get("tx_hash")
                if isinstance(tx_hash, str) and tx_hash:
                    return tx_hash, "refunded"
                return await self._adopt_sealed_verdict(job_id)
            logger.warning("Escrow refund for %s was not successful: %s", job_id, result)
        except _OPS_ERRORS as e:
            logger.error("Failed to refund escrow %s: %s", job_id, e)
        return None

    async def _adopt_sealed_verdict(self, job_id: str) -> tuple[str, str] | None:
        """Adopt the escrow row's settled verdict when the settle response
        carried ``success`` but no ``tx_hash`` (#2860).

        Same rule as the job sweeper's ``_settlement_verdict``: a hashless
        success is not proof nothing settled — the chain may have recorded
        the verdict and its tx hash on the escrow row. Adopt only a
        released/refunded verdict whose hash is proven sealed-for-money
        (``tx_sealed_for_money`` on ``GET /rpc/transaction/{hash}`` —
        confirmed AND a block height; a failed-sealed row carries a
        height but moved no value, #3049); anything else stays deferred
        for the next pass.
        """
        try:
            escrow = await self._rpc_client.verify_escrow(job_id)
        except _OPS_ERRORS as e:
            logger.warning("Escrow verdict read for %s failed (%s); still deferring", job_id, e)
            return None
        if not escrow:
            return None
        state = escrow.get("state")
        if state not in {"released", "refunded"}:
            return None
        tx_hash = escrow.get("release_tx_hash") if state == "released" else escrow.get("refund_tx_hash")
        if not isinstance(tx_hash, str) or not tx_hash:
            logger.error(
                "Escrow %s reports %s but carries no tx hash; still deferring",
                job_id,
                state,
            )
            return None
        try:
            tx = await self._rpc_client.get_transaction(tx_hash)
        except _OPS_ERRORS as e:
            logger.warning("Seal check for escrow %s tx %s failed (%s); still deferring", job_id, tx_hash, e)
            return None
        if tx is None or not tx_sealed_for_money(tx):
            logger.warning(
                "Escrow %s reports %s but tx %s is not sealed-for-money (status=%r); still deferring",
                job_id,
                state,
                tx_hash,
                (tx or {}).get("status"),
            )
            return None
        logger.warning(
            "Escrow %s settle response lacked tx_hash; adopted sealed %s verdict %s",
            job_id,
            state,
            tx_hash,
        )
        return tx_hash, state


def _env_int(name: str, default: int) -> int:
    """Read an integer setting from the environment with a safe fallback."""
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def _default_session_factory() -> AbstractAsyncContextManager[AsyncSession]:
    """Return a context manager for a new market database session."""
    return get_session_context()
