"""Chain-verdict mirroring for the market job sweeper (#5076 extraction).

The module-size ratchet (2000-line ceiling) forced the cluster out of
``market_job_sweeper.py``: everything that reads the chain escrow of a
payment the market did not settle itself and mirrors the proven terminal
verdict — the #3969 escrowed-row scan, the #4558 never-existent expiry,
and the #5076 unheld-payment adoption — plus the shared scan constants.
The mixin is part of ``MarketJobSweeper`` and calls its CAS/settlement
helpers through ``self``; nothing here is importable machinery for other
services.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.market import BlockchainRPCClient
from aitbc.utils.tx_status import tx_sealed_for_money

from ..domain.market import MarketJob, MarketJobPayment
from .market_job_phantom import phantom_lock_check
from .market_service.shared import (
    alias_lock_binds_market_job,
    escrow_binding_matches,
    resolve_escrow_key,
)

logger = get_logger(__name__)

META_SETTLE_DEFERRAL_FIRST_AT = "settle_deferral_first_at"

_ESCROW_HELD_PAYMENT = frozenset({"escrowed", "refund_pending"})


def _settleable_job_clause():
    """#1783: jobs under an open dispute (disputed_at set, dispute_cleared_at
    unset) are invisible to both the release and refund passes."""
    return or_(col(MarketJob.disputed_at).is_(None), col(MarketJob.dispute_cleared_at).is_not(None))


class VerdictMirrorMixin:
    """The chain-verdict mirroring half of the market job sweeper."""

    if TYPE_CHECKING:
        # The mixin's host surface: ``MarketJobSweeper`` provides the CAS
        # primitives, the settlement-verdict writer, the alias proof, the
        # deferral-stamp parser, the rpc client and the scan tuning. These
        # declarations exist only for the type checker — at runtime the
        # concrete class binds them.
        _rpc_client: BlockchainRPCClient
        batch_size: int
        settle_max_seconds: int
        refund_grace_seconds: int
        _verdict_scan_cursor: str | None

        @staticmethod
        async def _cas_payment_status(
            session: AsyncSession,
            payment_id: str,
            from_statuses: frozenset[str] | str,
            values: dict[str, Any],
        ) -> bool: ...

        @staticmethod
        def _deferral_first_at(meta: dict[str, Any]) -> datetime | None: ...

        async def _adopt_escrow_verdict(
            self,
            session: AsyncSession,
            job: MarketJob,
            payment: MarketJobPayment,
            meta: dict[str, Any],
            escrow: dict[str, Any],
            now: datetime,
            from_statuses: frozenset[str] = _ESCROW_HELD_PAYMENT,
        ) -> bool: ...

        async def _alias_adoption_proven(
            self,
            session: AsyncSession,
            job: MarketJob,
            escrow_key: str,
            escrow: dict[str, Any],
        ) -> bool: ...

    async def _adopt_chain_verdicts(self, session: AsyncSession, now_naive: datetime) -> int:
        """#3969: mirror terminal chain verdicts the market never drove.

        QUEUED/RUNNING jobs enter neither the release nor the refund pass,
        so when the escrow backing their payment resolves outside the market
        — the live case: the coordinator sweep refunds the alias-bound
        ``atask_*`` escrow after the underlying job dies, repaying the buyer
        on-chain — the payment row keeps claiming ``escrowed`` forever. The
        mirror then lies in both directions: the operator sees locked funds
        that no longer exist, and a later settle pass would attempt to move
        money already moved. Each sweep reads the alias-aware chain escrow
        of every escrowed payment and adopts a terminal verdict
        (``released``/``refunded``) into the payment mirror. QUEUED/RUNNING
        lifecycle state is untouched — the expiry and settlement paths own
        it; the access-token gate already fails closed on the live verify.
        COMPLETED rows are included because the normal release pass can be
        deliberately far in the future (the job expiry plus grace period):
        for them a proven terminal verdict also writes the terminal settlement
        lifecycle state through the same ``_adopt_escrow_verdict`` helper the
        settlement paths use. Absent or non-terminal rows are skipped:
        absence is ambiguous (prune vs never-existed) and must never rewrite
        the mirror.
        """
        release_cutoff = now_naive - timedelta(seconds=self.refund_grace_seconds)
        stmt = (
            select(MarketJob, MarketJobPayment)
            .join(MarketJobPayment, col(MarketJob.payment_id) == MarketJobPayment.id)
            .where(col(MarketJobPayment.status) == "escrowed")
            .where(col(MarketJobPayment.escrowed_at).is_not(None))
            # QUEUED/RUNNING rows are the original hole: they enter neither
            # settle pass. COMPLETED joins them only while the release pass is
            # still gated behind a future job expiry; once the row is due, the
            # first settle attempt and deterministic-refusal machinery keep
            # their existing ownership. This pass still never scans
            # FAILED/CANCELED/EXPIRED rows here — their refund pass owns the
            # first settle attempt and deterministic-refusal adoption.
            .where(
                or_(
                    col(MarketJob.state).in_({"QUEUED", "RUNNING"}),
                    and_(
                        col(MarketJob.state) == "COMPLETED",
                        col(MarketJob.expires_at).is_not(None),
                        col(MarketJob.expires_at) >= release_cutoff,
                    ),
                )
            )
            .where(_settleable_job_clause())
        )
        # #4558 r3: batch-starvation-safe scan. The scan set permanently
        # holds correct non-terminal rows (escrow present, state active —
        # they are re-probed and stepped over every pass), so an unordered
        # head-limited batch starves every row behind the first batch_size
        # inhabitants: the validator's probe (50 permanent non-terminal
        # rows ahead of one proven phantom) never even observed the phantom
        # in 3 sweeps. Deterministic payment-id ordering plus a rotating
        # keyset cursor — the same shape as the #4553 stale-bid scan —
        # drains the scan set across sweeps: a permanent row is probed and
        # stepped over instead of occupying the head of every later sweep.
        # Correctness never depends on the cursor surviving a restart —
        # a reset simply restarts the rotation, bounded by the scan size.
        if self._verdict_scan_cursor is not None:
            stmt = stmt.where(col(MarketJobPayment.id) > self._verdict_scan_cursor)
        stmt = stmt.order_by(col(MarketJobPayment.id).asc()).limit(self.batch_size + 1)
        rows = list((await session.execute(stmt)).all())
        page = rows[: self.batch_size]
        if len(rows) > self.batch_size and page:
            self._verdict_scan_cursor = page[-1][1].id
        else:
            self._verdict_scan_cursor = None
        adopted = 0
        for job, payment in page:
            if payment is not None and await self._adopt_one_chain_verdict(session, job, payment, now_naive):
                adopted += 1
        return adopted

    async def _sealed_chain_verdict_row(
        self,
        job: MarketJob,
        escrow: dict[str, Any],
        state: str,
    ) -> dict[str, Any] | None:
        """Return the chain verdict row only when its settlement tx is sealed for money."""
        tx_hash = escrow.get("release_tx_hash") if state == "released" else escrow.get("refund_tx_hash")
        if not tx_hash:
            return None
        try:
            tx = await self._rpc_client.get_transaction(tx_hash)
        except Exception as e:  # noqa: BLE001
            logger.debug("Verdict-adoption tx check failed for job %s tx %s: %s", job.id, tx_hash, e)
            return None
        if tx is None or not tx_sealed_for_money(tx):
            return None
        verdict_row = dict(escrow)
        verdict_row["state"] = state
        return verdict_row

    @staticmethod
    def _chain_verdict_payment_values(
        state: str,
        escrow: dict[str, Any],
        meta: dict[str, Any],
        now_naive: datetime,
    ) -> dict[str, Any]:
        """Payment mirror values for a terminal chain verdict."""
        if state == "refunded":
            values: dict[str, Any] = {
                "status": "refunded",
                "refunded_at": now_naive,
                "updated_at": now_naive,
                "meta_data": meta,
            }
            tx_hash = escrow.get("refund_tx_hash")
            if tx_hash:
                values["refund_transaction_hash"] = tx_hash
            refunded_amount = escrow.get("refunded_amount")
            if refunded_amount is not None:
                values["refunded_amount"] = Decimal(str(refunded_amount))
            return values
        values = {
            "status": "released",
            "released_at": now_naive,
            "updated_at": now_naive,
            "meta_data": meta,
        }
        tx_hash = escrow.get("release_tx_hash")
        if tx_hash:
            values["transaction_hash"] = tx_hash
        released_amount = escrow.get("released_amount")
        if released_amount is not None:
            values["released_amount"] = Decimal(str(released_amount))
        return values

    async def _adopt_one_chain_verdict(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        now_naive: datetime,
    ) -> bool:
        """Mirror a terminal chain verdict into one escrowed payment. False = nothing adopted."""
        escrow_key = resolve_escrow_key(job)
        try:
            escrow = await self._rpc_client.verify_escrow(escrow_key)
        # an unverifiable escrow must not rewrite the mirror
        except Exception as e:  # noqa: BLE001
            logger.debug("Verdict-adoption escrow check failed for job %s: %s", job.id, e)
            return False
        if not escrow:
            return await self._expire_never_existent_escrowed_payment(session, job, payment, now_naive, escrow_key)
        # A present escrow resolves the continuous-absence observation the
        # never-existent bound below relies on — clear its stamp so a later
        # absence window starts fresh.
        if (payment.meta_data or {}).get(META_SETTLE_DEFERRAL_FIRST_AT):
            meta = dict(payment.meta_data or {})
            meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
            payment.meta_data = meta
            payment.updated_at = now_naive
            session.add(payment)
        state = str(escrow.get("state") or "").lower()
        if state not in {"released", "refunded"}:
            return False
        meta = dict(payment.meta_data or {})
        meta["verdict_adopted_from_chain"] = state
        meta["verdict_adoption_escrow_key"] = escrow_key
        if job.state == "COMPLETED":
            # A COMPLETED job is already at the settlement boundary, so the
            # mirror can adopt the full terminal lifecycle verdict — but only
            # with the same sealed-for-money proof the settlement paths demand.
            # The release pass may be gated behind a far-future expires_at;
            # without this branch a direct chain release leaves payment_status
            # escrowed for that whole window even though the money has moved.
            verdict_row = await self._sealed_chain_verdict_row(job, escrow, state)
            if verdict_row is None:
                return False
            if not await self._adopt_escrow_verdict(session, job, payment, meta, verdict_row, now_naive):
                return False
        else:
            values = self._chain_verdict_payment_values(state, escrow, meta, now_naive)
            async with session.begin_nested():
                flipped = await self._cas_payment_status(session, payment.id, _ESCROW_HELD_PAYMENT, values)
                if not flipped:
                    return False
                await session.execute(
                    update(MarketJob).where(col(MarketJob.id) == job.id).values(payment_status=state, updated_at=now_naive)
                )
        logger.warning(
            "Adopted chain verdict '%s' for payment %s (job %s, key %s) — the escrow resolved outside the market",
            state,
            payment.id,
            job.id,
            escrow_key,
        )
        return True

    async def _expire_never_existent_escrowed_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        now_naive: datetime,
        escrow_key: str,
    ) -> bool:
        """#4558: expire an escrowed payment whose escrow stays confirmed-absent
        past the settle bound — the verdict-adoption scan's dead-end trap.

        QUEUED/RUNNING jobs enter neither settle pass, so an escrowed payment
        backing a never-existent escrow (test residue, garbage writes — the
        live case: the Dec-3 test batch on node2 polling 404s for 8 days) used
        to scan forever: absence was skipped as ambiguous with no bound. The
        shape mirrors #2442's ``_dead_end_pending_payment``: the first absent
        answer stamps the shared deferral marker, and past
        ``settle_max_seconds`` one chain-level lock lookup decides. Only a
        proven phantom — no sealed ESCROW_LOCK anywhere — expires the payment
        (no funds ever moved, so expiry rewrites no money). A sealed lock or
        a failed lookup keeps it escrowed: the prune/never-existed ambiguity
        resolves in favour of the funds.
        """
        now = datetime.now(UTC)
        meta = dict(payment.meta_data or {})
        first_at = self._deferral_first_at(meta)
        if first_at is None:
            meta[META_SETTLE_DEFERRAL_FIRST_AT] = now.isoformat()
            payment.meta_data = meta
            payment.updated_at = now_naive
            session.add(payment)
            logger.warning(
                "Escrowed payment %s on job %s (%s) has no escrow row at key %s; will expire if still absent after %ss",
                payment.id,
                job.id,
                job.state,
                escrow_key,
                self.settle_max_seconds,
            )
            return False
        elapsed = (now - first_at).total_seconds()
        if elapsed <= self.settle_max_seconds:
            return False
        phantom = await phantom_lock_check(self._rpc_client, job, escrow_key)
        if phantom is not True:
            logger.error(
                "Escrowed payment %s on job %s deferred %.0fs past the %ss bound; "
                "escrow row absent but lock lookup %s -- still escrowed",
                payment.id,
                job.id,
                elapsed,
                self.settle_max_seconds,
                "found a sealed ESCROW_LOCK" if phantom is False else "failed (unknown, not absent)",
            )
            return False
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        meta["expired_never_existent_escrow"] = escrow_key
        async with session.begin_nested():
            flipped = await self._cas_payment_status(
                session,
                payment.id,
                "escrowed",
                {"status": "expired", "updated_at": now_naive, "meta_data": meta},
            )
            if not flipped:
                return False
            await session.execute(
                update(MarketJob).where(col(MarketJob.id) == job.id).values(payment_status="expired", updated_at=now_naive)
            )
        logger.warning(
            "Escrowed payment %s on job %s expired after %.0fs: no escrow row and no sealed ESCROW_LOCK — "
            "the escrow never existed, no funds moved",
            payment.id,
            job.id,
            elapsed,
        )
        return True

    async def _adopt_terminal_verdict_for_unheld_payment(
        self,
        session: AsyncSession,
        job: MarketJob,
        payment: MarketJobPayment,
        now_naive: datetime,
        escrow_key: str,
        escrow: dict[str, Any],
        state: str,
        offer_provider: str | None,
    ) -> bool:
        """#5076: mirror a terminal chain verdict onto a pending/expired
        payment. False = nothing adopted.

        A never-escrowed row carries no prior proof at all — pin-confirm
        never ran or never proved the lock — so the first binding must
        happen here, at the strict standard the locked adoption applies:
        party+amount binding (a foreign terminal row squatting on the key
        is not this payment's verdict), the alias lock proof for aliased
        keys, and a settlement tx sealed for money (the S-8 dead-hash
        shape never rewrites the mirror). token_only rows never reach here
        — the guard at the top of the adoption probe returns first, so the
        foreign rail's verdict is never attributed and nothing is armed
        (#3968).
        """
        if not escrow_binding_matches(
            escrow,
            amount=payment.amount,
            buyer_address=job.buyer_address,
            provider_address=offer_provider or job.provider_address,
            provider_required=bool(offer_provider),
        ):
            logger.warning(
                "Unheld payment %s on job %s: terminal escrow at key %s fails party/amount binding — foreign row, not adopting",
                payment.id,
                job.id,
                escrow_key,
            )
            return False
        if escrow_key != job.id:
            if job.state in {"QUEUED", "RUNNING"}:
                # A live job competes for the key right now — the full
                # pin-confirm proof applies, active-claim tie-break included.
                if not await self._alias_adoption_proven(session, job, escrow_key, escrow):
                    return False
            else:
                # A terminal job's competition for the key is long settled,
                # and the exclusive-claim rule counts only ACTIVE claimants
                # (QUEUED/RUNNING) — it can never confirm a job whose
                # lifecycle already ended. What proves the historical
                # binding is the signed ESCROW_LOCK naming this market job:
                # it cannot be forged by the caller, and the party binding
                # above already matched the buyer. Nothing is armed by the
                # mirror write, so the signed lock is the whole proof.
                if not await alias_lock_binds_market_job(self._rpc_client, escrow, job):
                    return False
        verdict_row = await self._sealed_chain_verdict_row(job, escrow, state)
        if verdict_row is None:
            return False
        meta = dict(payment.meta_data or {})
        meta.pop(META_SETTLE_DEFERRAL_FIRST_AT, None)
        meta["verdict_adopted_from_chain"] = state
        meta["verdict_adoption_escrow_key"] = escrow_key
        from_statuses = frozenset({"pending", "expired"})
        if job.state == "COMPLETED":
            # Same full-lifecycle write the escrowed verdict path makes:
            # the release pass never scans a payment that was never
            # escrowed, so without this the terminal settlement lifecycle
            # state would never land.
            adopted = await self._adopt_escrow_verdict(
                session, job, payment, meta, verdict_row, now_naive, from_statuses=from_statuses
            )
            if not adopted:
                return False
        else:
            values = self._chain_verdict_payment_values(state, verdict_row, meta, now_naive)
            async with session.begin_nested():
                flipped = await self._cas_payment_status(session, payment.id, from_statuses, values)
                if not flipped:
                    return False
                await session.execute(
                    update(MarketJob).where(col(MarketJob.id) == job.id).values(payment_status=state, updated_at=now_naive)
                )
        logger.warning(
            "Adopted chain verdict '%s' for unheld payment %s (job %s, key %s) — the escrow settled outside the market",
            state,
            payment.id,
            job.id,
            escrow_key,
        )
        return True
