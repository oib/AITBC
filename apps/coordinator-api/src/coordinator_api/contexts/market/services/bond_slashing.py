"""Automatic provider-bond slashing (G5).

The on-chain `BOND_SLASH` transaction is already implemented in the blockchain node,
but the coordinator could only trigger it through the manual
`/market/providers/{provider_id}/bonds/slash` admin endpoint. This service
watches for the three conditions named in the architecture review and submits the
slash itself, with a deterministic rule and an auditable record.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_UP
from enum import StrEnum
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.exceptions import AITBCError, AmbiguousRequestError, NetworkError
from aitbc.network import AITBCHTTPClient
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.tx_status import tx_sealed_for_money
from aitbc.utils.units import UNITS_PER_AIT, ait_to_units, units_to_ait
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from ....config import settings
from ...infrastructure.domain import Job, Miner
from ...payments.provider_binding import miner_wallet_address
from ..domain.pending_bond_slash import (
    PendingBondSlash,
    PendingBondSlashStatus,
    utcnow,
)
from ....utils.rpc_parse import parse_account_nonce as _parse_account_nonce
from ..domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    _default_bond_min_amount,
    apply_bond_slash_cas,
    stage_bond_projection,
    suspension_event_id,
)
from starlette.concurrency import run_in_threadpool

logger = get_logger(__name__)

# Expected failure surface for the best-effort fallbacks below: aitbc helper
# errors (NetworkError & friends via AITBCError), chain-RPC response decode,
# lazy eth-account/crypto imports and signing (ValueError/ImportError),
# Decimal/unit conversion, and data-shape/runtime errors. NetworkError keeps
# its dedicated handler in slash() before this tuple is consulted.
_OPS_ERRORS: tuple[type[BaseException], ...] = (
    AITBCError,
    AttributeError,
    ImportError,
    InvalidOperation,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)

# G5: track the next slash-authority nonce in-memory so multiple BOND_SLASH
# transactions submitted before the next block is mined do not reuse the same
# on-chain nonce (the blockchain RPC would return the existing hash and the
# second slash would never be included).  This is per-coordinator-process state;
# on restart the chain account nonce is the safe baseline and any pending slash
# in the mempool will be observed by the next call's account lookup.
# #779: the counter is per process but hub runs two coordinator workers that
# sign from the same slash authority — the chain stays the only shared source
# of truth, so _get_nonce also reads the signer's pending mempool entries and
# _submit_slash_tx retries once on a nonce refusal.
_slash_nonce: int | None = None
_slash_nonce_ts: float = 0.0
_slash_nonce_lock = asyncio.Lock()
# #5086: the cache carries the time its batch started — while fresh it
# protects the in-flight admitted-but-unlisted window, but once stale a
# downward-disagreeing read resyncs it. Without the resync a nonce whose tx
# silently died (no refusal, so the #5054-family drop never fires) keeps the
# cache marching above the hole forever and no later slash can ever seal.
# 120s is far beyond the seal wait and the milliseconds-scale unlisted
# window, yet bounds a dead-cache stall to about one sweeper cycle.
_NONCE_CACHE_TTL_SECONDS = float(os.getenv("SLASH_NONCE_CACHE_TTL_SECONDS", "120"))
_MEMPOOL_PROBE_LIMIT = 100
# #4447: the reclaim's sealed-tx scan is sender+type scoped, so a small
# window suffices — slash txs are rare and newest-first ordering keeps the
# row's own submit near the head. #4463: a full first page is no longer
# "cannot tell" — the scan pages backwards with before_id until it finds
# the row's own tx, exhausts history, or reaches txs older than the row's
# first submit; the page cap is the remaining cannot-tell bound.
_SEALED_SLASH_SCAN_LIMIT = 100
_SEALED_SLASH_SCAN_MAX_PAGES = 50
# row.created_at is written by the coordinator clock, tx.created_at by the
# chain node's — a small skew margin keeps the horizon from clipping a
# legitimately submitted tx on a fast node clock.
_SEALED_SLASH_SCAN_CLOCK_SKEW = timedelta(minutes=5)


def _tx_created_naive(tx: dict[str, Any]) -> datetime | None:
    """Parse a tx row's ``created_at`` to naive UTC (the DB convention here).

    ``None`` when absent or unparseable — the caller treats the tx as
    undated and does not apply the first-submit horizon to it.
    """
    raw = tx.get("created_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _sealed_slash_tx_match(tx: dict[str, Any], row: PendingBondSlash, expected_amount: int | None) -> str | None:
    """Classify one sealed ``BOND_SLASH`` tx for a pending-slash row.

    ``"own"`` — payload carries this row's ``pending_id`` (#4207 identity).
    ``"untagged"`` — legacy tx with no tag that matches this row's bond
    (and amount when computable). ``None`` — not this row's. Callers must
    skip non-dict and unsealed txs before calling.
    """
    if not tx_sealed_for_money(tx):
        return None
    payload = tx.get("payload") or {}
    tag = str(payload.get("pending_id") or "")
    if tag:
        return "own" if tag == row.id else None
    # Untagged legacy tx: bond + slash amount is the best identity.
    if str(payload.get("bond_id") or "") != row.bond_id:
        return None
    if expected_amount is not None and payload.get("amount") != expected_amount:
        return None
    return "untagged"


def _is_nonce_refusal(exc: Exception) -> bool:
    """The rpc refused the tx on its nonce, embedded in the NetworkError
    detail. The node's admission texts (``_check_admission_account`` in the
    transactions RPC plus the mempool slot conflict) are 'nonce slot (...)
    already occupied', 'stale nonce for sender' and 'nonce too far ahead
    for sender' — #5054: the matcher carried only the slot text and a dead
    'invalid nonce' string no node emits, so the two live drift refusals
    never triggered the reset+retry and every later submit signed into the
    same wall. 'invalid nonce' stays as a legacy match for mixed-fleet
    nodes that still emit it."""
    s = str(exc).lower()
    return "nonce slot" in s or "invalid nonce" in s or "stale nonce" in s or "nonce too far ahead" in s


async def _drop_cached_slash_nonce() -> None:
    """#5054: release the process-wide nonce cache after a submit that
    produced no hash. The allocated nonce may never have entered the
    mempool; marching the cache forward past it opens a permanent gap —
    later txs queue behind a nonce that never exists, are recorded EXECUTED
    on mempool acceptance and never apply. Dropping is safe in every case:
    the next ``_get_nonce`` re-reads chain+mempool, and the mempool probe
    sees the tx when it WAS admitted."""
    global _slash_nonce, _slash_nonce_ts
    async with _slash_nonce_lock:
        _slash_nonce = None
        _slash_nonce_ts = 0.0


class SlashNonceUnavailableError(RuntimeError):
    """#2999: neither the account nonce read nor the mempool probe produced
    chain truth, so no safe nonce exists — submitting anyway would sign a
    guaranteed on-chain refusal that burns a bounded retry attempt."""


class SlashingCondition(StrEnum):
    DOWNTIME = "downtime"
    FRAUD = "fraud"
    BAD_RESULT = "bad_result"


# Deterministic rates: small for transient unavailability, severe for deliberate fraud.
_SLASH_RATES: dict[SlashingCondition, Decimal] = {
    SlashingCondition.DOWNTIME: Decimal("0.10"),
    SlashingCondition.FRAUD: Decimal("0.50"),
    SlashingCondition.BAD_RESULT: Decimal("0.30"),
}

# #2976: pre-burn appeal window for AUTOMATIC slashes. Detection enqueues a
# durable pending_bond_slash row and freezes eligibility through the #2966
# suspension meta flag; the sweeper executes the existing submit+CAS path once
# the window expires. ``fraud`` has no window — a fraud appeal would be the
# authority appealing to itself — and BOND_SLASH_WINDOW_ENABLED=false restores
# the pre-window immediate execution for every condition.
_APPEAL_WINDOW_ENV: dict[SlashingCondition, str] = {
    SlashingCondition.DOWNTIME: "BOND_SLASH_WINDOW_DOWNTIME_SECONDS",
    SlashingCondition.BAD_RESULT: "BOND_SLASH_WINDOW_BAD_RESULT_SECONDS",
}
_APPEAL_WINDOW_DEFAULTS: dict[SlashingCondition, int] = {
    SlashingCondition.DOWNTIME: 900,
    SlashingCondition.BAD_RESULT: 3600,
}
# ``suspended_by`` value marking a suspension the slash-window detector owns —
# the executor lifts it only when the LAST open pending row for the bond
# resolves, and never touches an operator suspension.
_AUTO_SLASH_SUSPENDED_BY = "bond-slash-window"
# Executor bounds: a claimed row that never records (crash between submit and
# CAS) is reclaimed after this age via a chain point-read; a row that keeps
# failing to submit lands FAILED after this many claims.
_STALE_EXECUTING_SECONDS = 600
_MAX_PENDING_ATTEMPTS = 3
_PENDING_EXECUTE_BATCH = 50
# #2995: statuses that count as "open" for the per-(job, condition) dedup —
# mirrors the partial unique index uq_pending_bond_slash_open_job_condition.
_OPEN_PENDING_STATUSES = (
    PendingBondSlashStatus.PENDING.value,
    PendingBondSlashStatus.EXECUTING.value,
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; falling back to %s", name, default)
        return default


def _appeal_window_seconds(condition: SlashingCondition) -> int | None:
    """Seconds a detected slash waits for appeal, or ``None`` for immediate.

    ``fraud`` never windows; ``BOND_SLASH_WINDOW_ENABLED=false`` windows
    nothing; a configured 0 window executes inline exactly like today.
    """
    if condition == SlashingCondition.FRAUD:
        return None
    enabled = os.getenv("BOND_SLASH_WINDOW_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return None
    env_name = _APPEAL_WINDOW_ENV.get(condition)
    if env_name is None:
        return None
    return _env_int(env_name, _APPEAL_WINDOW_DEFAULTS[condition])


@dataclass(frozen=True)
class SlashRule:
    condition: SlashingCondition
    rate: Decimal
    min_offenses: int = 1


def _job_bond_required(session: Session, job: Job) -> bool:
    """#4383: the same predicate dispatch uses, not just the constraint flag.

    ``COORDINATOR_BOND_REQUIRE`` and the payment-amount threshold force a bond
    the client never stamped in ``constraints``; reading only the flag left
    those jobs undispatchable-checked but un-slashable.
    """
    from ...infrastructure.services.jobs import bond_required_for_job

    return bond_required_for_job(session, job)


def _compute_slash_amount(bond: ProviderBond, condition: SlashingCondition) -> int:
    """Deterministic integer slash amount in compute-units (#5047).

    This used to round ``bond.amount * rate`` up to an integer number of
    whole AIT — a 1 AIT bond hit by a 10% slash lost 1 AIT (everything)
    instead of 0.1 AIT. The chain settles integer compute-units
    (1 AIT = 36,000,000), so the slash is exact at unit granularity;
    rounding up to the nearest unit never under-slash by more than
    1/36,000,000 AIT. ``slash_amount_units`` now genuinely carries units.
    """
    rate = _SLASH_RATES.get(condition, Decimal("0.10"))
    amount_units = int((bond.amount * rate * UNITS_PER_AIT).to_integral_value(rounding=ROUND_UP))
    if amount_units <= 0:
        return 0
    bond_units = ait_to_units(bond.amount)
    if amount_units > bond_units:
        amount_units = bond_units
    return amount_units


def _env_evm_address(name: str) -> str:
    """Read an EVM address from the environment, strictly validated.

    Empty/unset stays empty (the caller's missing-config checks handle it); a
    *malformed* value raises instead of propagating a string that can never
    compare equal to any real address.
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return ""
    return canonical_address(raw, strict=True)


def _miner_wallet(miner: Miner) -> str | None:
    return miner_wallet_address(miner)


def _bond_payout_wallet(bond: ProviderBond, miner: Miner | None) -> str:
    """Wallet a slash binds/pays out under.

    The creation-verified wallet recorded on the bond (``meta.chain_provider``,
    written at bond create/top-up since #1915) is authoritative — the miner's
    live ``capabilities["wallet_address"]`` is mutable via
    ``PUT /miners/{id}/capabilities`` and may have changed since the proof, so
    it is only the fallback for bonds predating meta recording (#1995).
    """
    proven = (bond.meta or {}).get("chain_provider")
    if isinstance(proven, str) and proven:
        return proven
    if miner is None:
        return ""
    return _miner_wallet(miner) or ""


class BondSlashingService:
    """Submit BOND_SLASH transactions when a provider violates its bond terms."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.blockchain_rpc_url = settings.blockchain_rpc_url
        # Addresses come from env at a configuration boundary: strict
        # canonicalisation converts malformed values (e.g. an inline `#` comment
        # that systemd EnvironmentFile does not strip) into an immediate error
        # instead of a silent every-comparison-fails mismatch downstream.
        self.slash_authority = _env_evm_address("BOND_SLASH_AUTHORITY_ADDRESS")
        from aitbc.utils import resolve_secret

        self.slash_private_key = self._validated_slash_private_key(
            resolve_secret("BOND_SLASH_PRIVATE_KEY"), self.slash_authority
        )
        self.bond_burn_address = _env_evm_address("BOND_BURN_ADDRESS")
        self.chain_id = resolve_chain_id()
        self.tx_fee = int(os.getenv("BOND_SLASH_TX_FEE", "36"))

    @staticmethod
    def _validated_slash_private_key(private_key: str, authority: str) -> str:
        """Return the private key only if it controls the configured authority.

        A slash signed by the wrong key will be rejected on-chain. Clearing the
        key here makes every slash call fail-safe ("slashing not configured")
        and logs the mismatch so it is visible in the coordinator logs.
        """
        if not private_key or not authority:
            return private_key
        from eth_account import Account  # function-local: keeps the

        # coincurve/eth-keys chain out of the coordinator import graph
        try:
            derived = Account.from_key(private_key).address
        except (TypeError, ValueError) as exc:
            logger.error("BOND_SLASH_PRIVATE_KEY is not a valid private key: %s", exc)
            return ""
        if derived.lower() != authority.lower():
            logger.error(
                "BOND_SLASH_PRIVATE_KEY does not match BOND_SLASH_AUTHORITY_ADDRESS: derived %s, expected %s",
                derived,
                authority,
            )
            return ""
        return private_key

    def _bond_for_job(self, job: Job) -> ProviderBond | None:
        """Return the active/locked bond backing a job, if any."""
        if not (job.assigned_miner_id and job.payment_id):
            return None
        miner = self.session.get(Miner, job.assigned_miner_id)
        if not miner:
            return None
        # No wallet gate here: the payout wallet resolves from the bond's
        # proven meta at slash time (#1995), so a capabilities-wallet change
        # or removal must not hide an existing bond from this lookup.

        # #5046: SHORTFALL belongs in the selection — a bond slashed below
        # its floor still holds escrowed funds, and violations on the
        # provider's other in-flight jobs must keep slashing it. New
        # dispatch already excludes shortfall bonds elsewhere, so this
        # widens nothing but the penalty path; the executor has accepted
        # SHORTFALL all along.
        slashable = {
            ProviderBondStatus.ACTIVE.value,
            ProviderBondStatus.LOCKED.value,
            ProviderBondStatus.SHORTFALL.value,
        }
        base_stmt = select(ProviderBond).where(
            ProviderBond.bond_id != "",
            ProviderBond.__table__.c.status.in_(slashable),  # type: ignore[attr-defined]
        )

        # If the job named an exact bond_id, prefer it.
        if job.constraints:
            bond_id = job.constraints.get("bond_id")
            if bond_id:
                bond = self.session.exec(base_stmt.where(ProviderBond.bond_id == str(bond_id))).first()
                if bond:
                    return bond

        # Fall back only when the provider has exactly one candidate row —
        # provider_id is indexed but not unique, so .first() can bind the
        # wrong bond. The selection tiers active/locked ahead of shortfall:
        # widening the ambiguity count naively would let a provider escape
        # slashing entirely by carrying a dead shortfall row next to its
        # active bond (two rows -> 'ambiguous' -> nothing slashes), which is
        # a worse hole than the one being fixed.
        bonds = list(self.session.exec(base_stmt.where(ProviderBond.provider_id == miner.id)).all())
        activeish = [b for b in bonds if b.status in {ProviderBondStatus.ACTIVE.value, ProviderBondStatus.LOCKED.value}]
        shortfall = [b for b in bonds if b.status == ProviderBondStatus.SHORTFALL.value]
        for tier in (activeish, shortfall):
            if len(tier) == 1:
                return tier[0]
            if len(tier) > 1:
                logger.warning(
                    "Multiple slashable bonds for provider %s; job %s must name bond_id in constraints",
                    miner.id,
                    job.id,
                )
                return None
        return None

    def _compute_slash_amount(self, bond: ProviderBond, condition: SlashingCondition) -> int:
        return _compute_slash_amount(bond, condition)

    async def slash(self, job: Job, condition: SlashingCondition, evidence: str) -> dict[str, Any]:
        """Detect the condition; windowed slashes enqueue, the rest submit now."""
        if not self.slash_authority or not self.slash_private_key or not self.bond_burn_address:
            logger.warning("Bond slashing is not configured; skipping slash for job %s", job.id)
            return {"slashed": False, "reason": "slashing not configured"}

        if not await run_in_threadpool(_job_bond_required, self.session, job):
            return {"slashed": False, "reason": "job does not require a bond"}

        bond = await run_in_threadpool(self._bond_for_job, job)
        if not bond:
            logger.info("No active bond for job %s; nothing to slash", job.id)
            return {"slashed": False, "reason": "no active bond"}

        cooldown_skip = await self._downtime_cooldown_skip(job, bond, condition)
        if cooldown_skip is not None:
            return cooldown_skip

        # #5232: incident conditions are exactly-once per (job, condition).
        # The #2995 dedup covers only OPEN rows — once the first slash lands
        # EXECUTED it closes, and a re-fired decision (the service stopped
        # after sending; the verification/dispute flow re-runs post-restart)
        # would create a fresh row and burn the provider again for the same
        # single incident. DOWNTIME is exempt by design: continuous outages
        # re-slash deliberately under the cooldown above.
        if condition != SlashingCondition.DOWNTIME:
            executed = await run_in_threadpool(self._executed_pending_for, job.id, condition)
            if executed is not None:
                logger.info(
                    "Bond slash for job %s already executed as %s (%s) — incident penalties are exactly-once",
                    job.id,
                    executed.id,
                    condition.value,
                )
                return {
                    "slashed": False,
                    "reason": "incident already slashed — exactly-once per job and condition",
                    "pending_id": executed.id,
                    "already_slashed": True,
                }

        # #2976: windowed conditions enqueue a pending row + eligibility
        # suspension instead of submitting inline; fraud, the kill-switch and
        # a 0-second window keep the immediate path.
        window = _appeal_window_seconds(condition)
        if window is not None and window > 0:
            return await self._enqueue_pending_slash(job, bond, condition, evidence, window)
        return await self._execute_immediate_slash(job, bond, condition, evidence)

    async def _execute_immediate_slash(
        self, job: Job, bond: ProviderBond, condition: SlashingCondition, evidence: str
    ) -> dict[str, Any]:
        """#4429: the immediate path (fraud, kill-switch, 0s window) records the
        same durable ``pending_bond_slash`` marker as the windowed executor —
        claimed to EXECUTING before the chain submit — so an ambiguous submit
        answer leaves a row ``_reclaim_stale_executing`` reconciles from chain
        truth + the ``pending_id`` mempool probe, instead of an unrecorded
        slash that a re-run submits again. No eligibility suspension is
        written: the immediate path never froze it, and
        ``_post_execute_pending`` only lifts a suspension the detector wrote.
        """
        row, early = await self._record_immediate_pending(job, bond, condition, evidence)
        if early is not None:
            return early
        if row is None:
            return {"slashed": False, "reason": "slash marker unavailable"}
        outcome, recorded = await self._execute_pending_row(row)
        if outcome == "submitted":
            # #5045: the tx is in flight — nothing is slashed yet. The
            # confirmation pass books the bond write and the EXECUTED marker
            # once the chain shows the effect.
            return {
                "slashed": False,
                "reason": "slash submitted — awaiting chain confirmation",
                "pending_id": row.id,
            }
        if outcome == "ambiguous":
            return {
                "slashed": False,
                "reason": "slash submit outcome ambiguous — left executing for chain-truth reclaim",
                "pending_id": row.id,
            }
        if outcome == "skipped":
            return {
                "slashed": False,
                "reason": "slash submit already in flight",
                "pending_id": row.id,
            }
        # moot / retried / failed — the row carries last_error; surface it so
        # callers see the same failure detail the inline path returned, and
        # the durable row lets the sweeper retry or fail it bounded.
        detail = row.last_error or outcome
        return {
            "slashed": False,
            "reason": detail,
            "error": detail,
            "pending_id": row.id,
        }

    async def _record_immediate_pending(
        self,
        job: Job,
        bond: ProviderBond,
        condition: SlashingCondition,
        evidence: str,
    ) -> tuple[PendingBondSlash | None, dict[str, Any] | None]:
        """#4429: write the durable marker row for an immediate slash — the
        ``_enqueue_pending_slash`` shape minus the appeal window and minus the
        eligibility suspension (immediate slashes never froze eligibility).
        ``window_ends_at`` is now, so the row is due for the same inline
        ``_execute_pending_row`` claim — and, if this process dies first, for
        the sweeper's ``execute_due_pending`` pass.

        Returns ``(row, None)`` on success or ``(None, early-exit result)`` —
        an open row for the same (job, condition) or a ``_prepare_slash``
        refusal, neither of which creates a second chain submit.
        """
        open_row = self._open_pending_for(job.id, condition)
        if open_row is not None:
            return None, {
                "slashed": False,
                "reason": "slash already pending",
                "pending_id": open_row.id,
            }
        prepared = await self._prepare_slash(job, bond, condition)
        if isinstance(prepared, dict):
            return None, prepared
        slash_amount, _provider, bond_id, _expected_amount, _expected_updated_at, bond_pk = prepared

        now = utcnow()
        pending = PendingBondSlash(
            job_id=job.id,
            bond_id=bond_id,
            bond_pk=bond_pk,
            provider_id=bond.provider_id,
            condition=condition.value,
            slash_rate=str(_SLASH_RATES.get(condition, Decimal("0.10"))),
            slash_amount_units=slash_amount,
            pre_slash_amount_units=ait_to_units(bond.amount),
            evidence=evidence,
            suspension_event_id=suspension_event_id(bond) or "",
            detected_at=now,
            window_ends_at=now,
        )
        self.session.add(pending)
        try:
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async
        except IntegrityError:
            # sync Session (sqlmodel)
            # Lost the dedup race — the partial unique index rejected the
            # second open row for this (job, condition); report the winner.
            self.session.rollback()  # ratchet: unawaited-async
            winner = self._open_pending_for(job.id, condition)
            logger.info(
                "Immediate bond slash for job %s lost dedup race; open row is %s",
                job.id,
                winner.id if winner else "<unknown>",
            )
            return None, {
                "slashed": False,
                "reason": "slash already pending",
                "pending_id": winner.id if winner else "",
            }
        logger.info(
            "Immediate bond slash for job %s recorded as %s (%s)",
            job.id,
            pending.id,
            condition.value,
        )
        return pending, None

    def _open_pending_for(self, job_id: str, condition: SlashingCondition) -> PendingBondSlash | None:
        """#2995: the open (pending/executing) row for this job+condition, if any."""
        return self.session.exec(
            select(PendingBondSlash).where(
                col(PendingBondSlash.job_id) == job_id,
                col(PendingBondSlash.condition) == condition.value,
                col(PendingBondSlash.status).in_(_OPEN_PENDING_STATUSES),
            )
        ).first()

    def _executed_pending_for(self, job_id: str, condition: SlashingCondition) -> PendingBondSlash | None:
        """#5232: the EXECUTED row for this job+condition, if the incident was
        ever slashed — the exactly-once evidence. Terminal FAILED/CANCELLED
        rows deliberately do not surface here: they mean the slash verifiably
        never happened, so a fresh attempt is the legitimate retry."""
        return self.session.exec(
            select(PendingBondSlash).where(
                col(PendingBondSlash.job_id) == job_id,
                col(PendingBondSlash.condition) == condition.value,
                col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTED.value,
            )
        ).first()

    async def _enqueue_pending_slash(
        self,
        job: Job,
        bond: ProviderBond,
        condition: SlashingCondition,
        evidence: str,
        window_seconds: int,
    ) -> dict[str, Any]:
        """#2976: record the violation and freeze eligibility — no chain tx.

        Creates the durable ``pending_bond_slash`` row with the slash amount
        snapshotted at detection, and — only when the bond is not already
        suspended — writes the #2966 suspension meta flag so
        ``is_provider_eligible`` reports False while the appeal window runs.
        ``ProviderBond.status`` is untouched: the slasher keeps selecting the
        row and compound violations add independent pending rows. An existing
        suspension (operator or an earlier pending row) is never clobbered —
        the new row just records the live ``suspension_event_id``.

        #2995: at most one OPEN row per (job, condition). The sweeper
        re-detects the same stale job every pass; without the dedup each
        pass queued another slash for the same violation and every open row
        would submit its own BOND_SLASH at window expiry.
        """
        open_row = self._open_pending_for(job.id, condition)
        if open_row is not None:
            return {
                "slashed": False,
                "reason": "slash already pending appeal window",
                "pending_id": open_row.id,
                "window_ends_at": open_row.window_ends_at.isoformat(),
            }
        prepared = await self._prepare_slash(job, bond, condition)
        if isinstance(prepared, dict):
            return prepared
        slash_amount, _provider, bond_id, _expected_amount, _expected_updated_at, bond_pk = prepared

        now = utcnow()
        existing_event = suspension_event_id(bond)
        pending = PendingBondSlash(
            job_id=job.id,
            bond_id=bond_id,
            bond_pk=bond_pk,
            provider_id=bond.provider_id,
            condition=condition.value,
            slash_rate=str(_SLASH_RATES.get(condition, Decimal("0.10"))),
            slash_amount_units=slash_amount,
            pre_slash_amount_units=ait_to_units(bond.amount),
            evidence=evidence,
            suspension_event_id=existing_event or "",
            detected_at=now,
            window_ends_at=now + timedelta(seconds=window_seconds),
        )
        self.session.add(pending)
        if existing_event is None:
            # The first pending row on an unsuspended bond owns the suspension
            # event — its own id — so a slash appeal binds
            # slash_event_id == suspension_event_id == pending.id.
            pending.suspension_event_id = pending.id
            suspended_meta = {
                **(bond.meta or {}),
                "suspension_event_id": pending.id,
                "suspended_at": datetime.now(UTC).isoformat(),
                "suspended_by": _AUTO_SLASH_SUSPENDED_BY,
                "suspension_reason": f"auto-slash-pending:{pending.id} condition={condition.value}",
            }
            if not stage_bond_projection(self.session, bond, meta=suspended_meta):
                # sync Session (sqlmodel)
                self.session.rollback()  # ratchet: unawaited-async
                return {"slashed": False, "reason": "bond changed during slash-window enqueue"}
        try:
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async
        except IntegrityError:
            # sync Session (sqlmodel)
            # #2995: lost the dedup race — the partial unique index rejected
            # the second open row for this (job, condition). Roll back the
            # staged suspension write with it and report the winner.
            self.session.rollback()  # ratchet: unawaited-async
            winner = self._open_pending_for(job.id, condition)
            logger.info(
                "Bond slash enqueue for job %s lost dedup race; open row is %s",
                job.id,
                winner.id if winner else "<unknown>",
            )
            return {
                "slashed": False,
                "reason": "slash already pending appeal window",
                "pending_id": winner.id if winner else "",
            }
        logger.info(
            "Bond slash for job %s queued as %s (%s, %.0fs window)",
            job.id,
            pending.id,
            condition.value,
            window_seconds,
        )
        return {
            "slashed": False,
            "reason": "slash pending appeal window",
            "pending_id": pending.id,
            "window_ends_at": pending.window_ends_at.isoformat(),
        }

    async def _downtime_cooldown_skip(
        self, job: Job, bond: ProviderBond, condition: SlashingCondition
    ) -> dict[str, Any] | None:
        """G5 follow-up: avoid re-slashing the same continuous downtime incident
        every cycle. A new outage starts when the miner comes back online and
        then goes offline again (heartbeat newer than the last slash).

        Returns the skip result dict, or None when the slash may proceed."""
        if condition != SlashingCondition.DOWNTIME:
            return None
        try:
            cooldown_seconds = int(os.getenv("BOND_SLASH_DOWNTIME_COOLDOWN_SECONDS", "300"))
        except (TypeError, ValueError):
            cooldown_seconds = 300
        bond_meta = bond.meta or {}
        last_slash_str = bond_meta.get("last_downtime_slash_at")
        if not last_slash_str:
            return None
        last_slash = datetime.fromisoformat(str(last_slash_str))
        miner = await run_in_threadpool(self.session.get, Miner, job.assigned_miner_id)
        last_heartbeat = getattr(miner, "last_heartbeat", None)
        # A fresh heartbeat after the last slash means this is a new outage.
        if last_heartbeat and last_heartbeat > last_slash:
            return None
        if datetime.now(UTC) - last_slash < timedelta(seconds=cooldown_seconds):
            logger.info(
                "Downtime slash for job %s is within the %ss cooldown window; skipping",
                job.id,
                cooldown_seconds,
            )
            return {
                "slashed": False,
                "reason": "downtime slash within cooldown",
                "cooldown_seconds": cooldown_seconds,
            }
        return None

    async def _prepare_slash(
        self, job: Job, bond: ProviderBond, condition: SlashingCondition
    ) -> dict[str, Any] | tuple[int, str, str, Decimal, Any, Any]:
        """Compute the slash amount, resolve the provider wallet and snapshot
        the bond row for the post-submit CAS write.

        Returns an early-exit result dict, or
        ``(slash_amount, provider, bond_id, expected_amount, expected_updated_at, bond_pk)``."""
        slash_amount = self._compute_slash_amount(bond, condition)
        if slash_amount <= 0:
            return {"slashed": False, "reason": "computed slash amount is zero"}

        miner = await run_in_threadpool(self.session.get, Miner, job.assigned_miner_id)
        provider = _bond_payout_wallet(bond, miner)
        if not provider:
            return {"slashed": False, "reason": "miner has no wallet"}

        bond_id = bond.bond_id or f"bond-{provider}"

        await run_in_threadpool(self.session.refresh, bond)
        return slash_amount, provider, bond_id, bond.amount, bond.updated_at, bond.id

    def _build_slash_tx(self, bond_id: str, provider: str, slash_amount: int, *, pending_id: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "bond_id": bond_id,
            "provider": provider,
            # #5047: slash_amount is already compute-units end to end —
            # a second ait_to_units here shrank the burn 36,000,000-fold.
            "amount": slash_amount,
            "to": self.bond_burn_address,
        }
        if pending_id:
            # Per-violation identity (#4207): the pending row's id rides the
            # payload so the reclaim's mempool probe can tell THIS row's
            # in-flight submit apart from a compound sibling's on the same
            # bond — the chain tx otherwise carries no violation key.
            payload["pending_id"] = pending_id
        return {
            "from": self.slash_authority,
            "to": self.bond_burn_address,
            "amount": 0,
            "fee": self.tx_fee,
            "nonce": 0,
            "type": "BOND_SLASH",
            "chain_id": self.chain_id,
            "payload": payload,
        }

    async def _get_nonce(self, address: str) -> int:
        global _slash_nonce, _slash_nonce_ts
        chain_nonce: int | None = None
        try:
            client = AITBCHTTPClient(timeout=5.0)
            r = client.get(f"{self.blockchain_rpc_url}/rpc/account/{address}")
            chain_nonce = _parse_account_nonce(r)
            if chain_nonce is None:
                # #3015: HTTP 200 with a missing/invalid nonce is a malformed
                # response, not nonce 0 — the mempool probe below is the only
                # remaining source of truth.
                logger.warning(
                    "Account nonce response for %s carried no valid nonce; degrading to mempool probe",
                    address,
                )
        except (AITBCError, TypeError, ValueError) as e:
            logger.warning("Failed to fetch nonce for %s: %s", address, e)

        # #5136: the probe walks up from the sealed floor — a hole before
        # the first waiting entry is the usual case (the oldest tx is the
        # one that expires) and is the only slot that can land.
        pending = self._pending_mempool_nonce(address, floor=chain_nonce)
        if pending is not None:
            chain_nonce = pending if chain_nonce is None else max(chain_nonce, pending)

        if chain_nonce is None:
            # #2999/#3015: a failed or malformed read must not fabricate nonce
            # 0 — that submits a guaranteed-refused tx and spends one of the
            # bounded attempts on noise. Raise so the caller records a
            # truthful retryable failure.
            raise SlashNonceUnavailableError(
                f"could not establish slash-authority nonce for {address}: "
                "account nonce read and mempool probe both unavailable"
            )

        async with _slash_nonce_lock:
            now = time.monotonic()
            if _slash_nonce is None or chain_nonce > _slash_nonce:
                _slash_nonce = chain_nonce
                _slash_nonce_ts = now
            elif now - _slash_nonce_ts < _NONCE_CACHE_TTL_SECONDS:
                # In-flight window: the read cannot see the just-signed batch
                # yet — march forward or concurrent signers collide on a slot.
                _slash_nonce += 1
            else:
                # #5086: stale cache — the entries accounting for its lead are
                # neither sealed nor visible; they are dead, and the hole the
                # read reports is the only slot that can land. Resync downward.
                _slash_nonce = chain_nonce
                _slash_nonce_ts = now
            return _slash_nonce

    def _pending_mempool_nonce(self, sender: str, floor: int | None = None) -> int | None:
        """Lowest gap in the signer's pending-mempool nonce range (#5084);
        None when the mempool holds none or the probe fails (caller degrades
        to the sealed nonce, and the submit retry covers the
        admitted-but-unlisted window)."""
        try:
            client = AITBCHTTPClient(timeout=5.0)
            r = client.get(
                f"{self.blockchain_rpc_url}/rpc/mempool",
                params={
                    "chain_id": self.chain_id,
                    "limit": _MEMPOOL_PROBE_LIMIT,
                    "sender": sender,
                },
            )
        except (AITBCError, AttributeError, TypeError, ValueError) as e:
            logger.warning("Mempool nonce probe failed for %s: %s", sender, e)
            return None
        transactions = r.get("transactions") if isinstance(r, dict) else None
        # #4562: completeness comes from the pre-eviction metadata, not the
        # post-eviction page length — a raw window truncated at the cap can
        # shrink below it after sealed-entry eviction. raw_window_truncated
        # other than exactly False (truncated, or missing on older nodes)
        # degrades like a probe failure.
        if not isinstance(transactions, list) or r.get("raw_window_truncated") is not False:
            return None
        pending = [
            tx["nonce"]
            for tx in transactions
            if isinstance(tx, dict)
            and str(tx.get("from") or tx.get("sender") or "").lower() == sender.lower()
            and isinstance(tx.get("nonce"), int)
            and not isinstance(tx.get("nonce"), bool)
        ]
        if not pending:
            return None
        # #5084/#5136: the first free slot walking up from the sealed
        # account nonce, not from the lowest waiting one — a hole before
        # the first waiting entry (the oldest tx is the one that expires
        # or is refused) is the usual case and is the only slot that can
        # land; signing above it stalls behind the hole forever. Without a
        # floor (the account read failed) the lowest waiting nonce is the
        # best available start.
        from aitbc.crypto.nonce_selection import first_free_nonce

        start = floor if floor is not None else min(pending)
        return first_free_nonce(start, pending)

    async def _submit_slash_tx(self, tx: dict[str, Any], job_id: str) -> dict[str, Any] | None:
        """Assign the nonce, sign and submit. On a nonce refusal — the other
        uvicorn worker took the same slot — drop the cached counter, re-read
        chain+mempool, re-sign (the nonce is inside the signature) and resubmit
        exactly once; a second refusal is logged and reported unslashed."""
        result: dict[str, Any] | None = None
        for attempt in (0, 1):
            tx["nonce"] = await self._get_nonce(self.slash_authority)
            signed = self._sign_tx(tx)
            try:
                result = await self._submit_tx(tx, signed)
                if not (result.get("transaction_hash") or result.get("tx_hash")):
                    # #5054: a 200 without a hash is the same post-send
                    # ambiguity as a transport failure (the grant payout
                    # path's doctrine) — the tx may have been admitted.
                    # Recording it EXECUTED with hash 'unknown' is terminal:
                    # the chain-truth reclaim scans EXECUTING rows only.
                    # Raising into the ambiguous channel below drops the
                    # cached nonce on the way out.
                    raise AmbiguousRequestError(f"slash submit returned no transaction hash: {result}")
                break
            except AmbiguousRequestError:
                # Post-send failure (timeout/5xx): the tx may have been
                # admitted — never retry it here; the caller leaves the row
                # executing and the reclaim decides from chain truth (#4207).
                # #5054: drop the cached nonce either way — the re-read sees
                # the tx in the mempool probe when it was admitted, and avoids
                # the phantom-slot gap when it was not.
                await _drop_cached_slash_nonce()
                raise
            except NetworkError as e:
                if not _is_nonce_refusal(e):
                    # #5054: a definitive refusal consumed no chain slot —
                    # drop the cached nonce so the next submit re-reads
                    # chain+mempool instead of signing past the gap.
                    await _drop_cached_slash_nonce()
                    raise
                if attempt == 1:
                    logger.error("BOND_SLASH for job %s refused on nonce twice; slash not submitted", job_id)
                    return None
                logger.warning(
                    "BOND_SLASH nonce %s refused for job %s; re-reading chain+mempool and retrying once",
                    tx["nonce"],
                    job_id,
                )
                await _drop_cached_slash_nonce()
        return result

    def _sign_tx(self, tx: dict[str, Any]) -> str:
        from aitbc.crypto.crypto import sign_transaction_hash
        from eth_utils import keccak

        has_amount = "amount" in tx
        tx_for_sign = {k: v for k, v in tx.items() if k != "signature" and not (has_amount and k == "value")}
        canonical = json.dumps(tx_for_sign, sort_keys=True, separators=(",", ":")).encode()
        signing_hash = "0x" + keccak(canonical).hex()
        return sign_transaction_hash(signing_hash, self.slash_private_key)

    async def _submit_tx(self, tx: dict[str, Any], signature: str) -> dict[str, Any]:
        client = AITBCHTTPClient(timeout=10.0)
        body = {**tx, "signature": signature}
        return client.post(f"{self.blockchain_rpc_url}/rpc/transaction", json=body)

    # ------------------------------------------------------------------
    # #2976: appeal-window executor — the only path that submits BOND_SLASH
    # for windowed conditions. Driven by BondSlashSweeper.run_once.
    # ------------------------------------------------------------------

    async def execute_due_pending(self) -> dict[str, int]:
        """One executor pass: reclaim stale claims, then run due rows.

        Returns outcome counts for logging/tests. Detection never submits a
        chain transaction, so every windowed slash reaches the chain here.
        """
        counts = {
            "reconciled": 0,
            "submitted": 0,
            "retried": 0,
            "failed": 0,
            "moot": 0,
            "skipped": 0,
            "ambiguous": 0,
        }
        if not (self.slash_authority and self.slash_private_key and self.bond_burn_address):
            return counts
        now = utcnow()
        # #5045: rows whose submit finished carry a hash and a cleared
        # claimed_at — the confirmation pass scans them every sweep, so a
        # sealing slash is booked within one interval instead of the stale
        # horizon, and a tx that never lands returns to PENDING for a fresh
        # submit. The scan is the same chain-truth read the crash reclaim
        # uses; executing rows are rare, so the pass costs a few point reads.
        confirm_rows = list(
            self.session.exec(
                select(PendingBondSlash)
                .where(col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTING.value)
                .where(col(PendingBondSlash.claimed_at).is_(None))
                .where(col(PendingBondSlash.submitted_tx_hash) != "")
            ).all()
        )
        for row in confirm_rows:
            counts[await self._reclaim_stale_executing(row)] += 1
        stale_cutoff = now - timedelta(seconds=_STALE_EXECUTING_SECONDS)
        stale_rows = list(
            self.session.exec(
                select(PendingBondSlash)
                .where(col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTING.value)
                .where(col(PendingBondSlash.claimed_at).is_not(None))
                .where(col(PendingBondSlash.claimed_at) < stale_cutoff)
            ).all()
        )
        for row in stale_rows:
            counts[await self._reclaim_stale_executing(row)] += 1
        due_rows = list(
            self.session.exec(
                select(PendingBondSlash)
                .where(col(PendingBondSlash.status) == PendingBondSlashStatus.PENDING.value)
                .where(col(PendingBondSlash.window_ends_at) <= now)
                .order_by(col(PendingBondSlash.window_ends_at))
                .limit(_PENDING_EXECUTE_BATCH)
            ).all()
        )
        for row in due_rows:
            outcome, _recorded = await self._execute_pending_row(row)
            counts[outcome] += 1
        return counts

    def _claim_pending(self, row: PendingBondSlash) -> bool:
        """CAS-claim pending->executing; only the winner submits.

        The claim is committed before any chain I/O (#4208): ``executing``
        must be durable and visible to other workers and to
        ``_reclaim_stale_executing`` — an uncommitted claim used to leave a
        crash between submit and record looking like ``pending`` (the next
        pass slashed again) and held the sqlite write lock across the
        submit.
        """
        now = utcnow()
        result = self.session.execute(
            sa_update(PendingBondSlash)
            .where(col(PendingBondSlash.id) == row.id)
            .where(col(PendingBondSlash.status) == PendingBondSlashStatus.PENDING.value)
            .values(
                status=PendingBondSlashStatus.EXECUTING.value,
                claimed_at=now,
                attempts=PendingBondSlash.attempts + 1,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) != 1:
            self.session.rollback()
            return False
        # sync Session (sqlmodel)
        self.session.commit()  # ratchet: unawaited-async
        self.session.refresh(row)
        return True

    def _bond_for_pending(self, row: PendingBondSlash) -> ProviderBond | None:
        """Resolve the bond row the pending slash targets.

        Prefers the primary key pinned at detection; falls back to the
        (provider_id, bond_id) pair — the same lookup slash-appeal review uses.
        """
        if row.bond_pk:
            bond = self.session.get(ProviderBond, row.bond_pk)
            if bond is not None and bond.bond_id == row.bond_id:
                return bond
        return self.session.exec(
            select(ProviderBond).where(
                ProviderBond.provider_id == row.provider_id,
                ProviderBond.bond_id == row.bond_id,
            )
        ).first()

    async def _execute_pending_row(self, row: PendingBondSlash) -> tuple[str, dict[str, Any] | None]:
        """Claim and execute one due row.

        Returns ``(outcome bucket, recorded slash result)`` — the second
        element is a #4429-era remnant and always ``None`` since #5045:
        nothing is executed at submit time, so there is no inline result
        to hand back.
        """
        if not self._claim_pending(row):
            return "skipped", None
        try:
            return await self._run_claimed_pending(row)
        except AmbiguousRequestError as e:
            # Post-send submit failure (timeout/5xx): the tx may have been
            # admitted, so the row stays EXECUTING — putting it back to
            # pending would resubmit and burn the slash twice (#4207).
            # _reclaim_stale_executing decides from the chain point-read and
            # the payload's pending_id mempool probe.
            logger.error(
                "Ambiguous BOND_SLASH submit for pending slash %s (bond %s, job %s): %s — left executing for reclaim",
                row.id,
                row.bond_id,
                row.job_id,
                e,
            )
            return "ambiguous", None
        except NetworkError as e:
            logger.error("Network error executing pending bond slash %s: %s", row.id, e)
            return self._record_attempt_failure(row, e), None
        except _OPS_ERRORS as e:
            logger.error("Failed to execute pending bond slash %s: %s", row.id, e)
            return self._record_attempt_failure(row, e), None

    async def _run_claimed_pending(self, row: PendingBondSlash) -> tuple[str, dict[str, Any] | None]:
        """Submit+record body for a claimed row — the ONLY BOND_SLASH submit
        path since #4429 (windowed rows wait out their appeal window; the
        immediate path claims its marker row inline). Takes the
        detection-time amount snapshot off the row and stamps the row id into
        the tx payload so the reclaim's mempool probe can tell this row's
        in-flight submit apart from a compound sibling's on the same bond."""
        bond = self._bond_for_pending(row)
        slashable = {
            ProviderBondStatus.ACTIVE.value,
            ProviderBondStatus.LOCKED.value,
            ProviderBondStatus.SHORTFALL.value,
        }
        if bond is None or bond.status not in slashable or bond.bond_id != row.bond_id:
            self._finish_pending(row, PendingBondSlashStatus.CANCELLED, last_error="bond no longer slashable")
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async
            return "moot", None
        await run_in_threadpool(self.session.refresh, bond)
        slash_amount_units = min(row.slash_amount_units, ait_to_units(bond.amount))
        if slash_amount_units <= 0:
            self._finish_pending(row, PendingBondSlashStatus.CANCELLED, last_error="bond amount exhausted")
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async
            return "moot", None
        miner = self.session.get(Miner, row.provider_id)
        provider = _bond_payout_wallet(bond, miner)
        if not provider:
            return self._record_attempt_failure(row, RuntimeError("miner has no wallet")), None

        bond_id = bond.bond_id or row.bond_id

        tx = self._build_slash_tx(bond_id, provider, slash_amount_units, pending_id=row.id)
        result = await self._submit_slash_tx(tx, row.job_id or row.id)
        if result is None:
            return self._record_attempt_failure(row, RuntimeError("nonce refused twice")), None

        # #5045: mempool acceptance is not the slash. The tx hash only proves
        # admission — eviction, expiry or an apply rejection still burns
        # nothing, and a nonce gap strands the tx unsealed behind a slot that
        # may never fill. The row therefore stays EXECUTING with the hash
        # recorded, and the sweeper's confirmation pass — the same
        # pending_id scan the crash reclaim uses, whose tx_sealed_for_money
        # bar already excludes apply-failed rows — decides EXECUTED only
        # once the chain shows the effect. The bond book is decremented at
        # that point, never before.
        tx_hash = str(result.get("transaction_hash") or result.get("tx_hash") or "")
        self._mark_submitted(row, tx_hash)
        # sync Session (sqlmodel)
        self.session.commit()  # ratchet: unawaited-async
        return "submitted", None

    def _mark_submitted(self, row: PendingBondSlash, tx_hash: str) -> None:
        """#5045: the submit is in flight with a known hash — the row stays
        EXECUTING (never EXECUTED) until the confirmation pass sees the chain
        effect. ``claimed_at`` clears so the sweeper can tell a finished
        submit apart from a crashed one; the hash rides the row so a crash
        after this commit loses nothing the scan could not recover anyway
        (the payload's pending_id is the scan's identity, not this copy)."""
        row.submitted_tx_hash = tx_hash
        row.claimed_at = None
        row.updated_at = utcnow()
        self.session.add(row)

    def _finish_pending(
        self,
        row: PendingBondSlash,
        status: PendingBondSlashStatus,
        *,
        submitted_tx_hash: str = "",
        last_error: str = "",
    ) -> None:
        """Terminal/stage transition on the row; caller owns the commit."""
        row.status = status.value
        if submitted_tx_hash:
            row.submitted_tx_hash = submitted_tx_hash
        row.claimed_at = None
        row.last_error = last_error[:500]
        row.updated_at = utcnow()
        self.session.add(row)

    def _record_attempt_failure(self, row: PendingBondSlash, exc: BaseException) -> str:
        """Bounded retry: back to pending until _MAX_PENDING_ATTEMPTS, then FAILED.

        ``window_ends_at`` stays in the past so the next sweep retries
        immediately; the attempt counter (incremented at claim) bounds the
        loop. FAILED rows need operator attention — the violation was real but
        the slash could not be submitted.
        """
        if row.attempts >= _MAX_PENDING_ATTEMPTS:
            self._finish_pending(row, PendingBondSlashStatus.FAILED, last_error=str(exc))
            self.session.commit()
            logger.error(
                "Pending bond slash %s (bond %s, job %s) FAILED after %s attempts: %s",
                row.id,
                row.bond_id,
                row.job_id,
                row.attempts,
                exc,
            )
            return "failed"
        self._finish_pending(row, PendingBondSlashStatus.PENDING, last_error=str(exc))
        self.session.commit()
        return "retried"

    def _post_execute_pending(self, row: PendingBondSlash) -> None:
        """Post-execution bookkeeping once a pending row lands EXECUTED.

        Suspension lift rule: the auto-slash suspension covers ALL pending rows
        detected under one ``suspension_event_id`` (compound violations), so it
        is lifted only when no pending/executing rows remain for the bond AND
        the live suspension is still the one the detector wrote
        (``suspended_by == _AUTO_SLASH_SUSPENDED_BY``). An operator suspension
        is never lifted here. In the same commit, open slash appeals bound to
        the lifted event close as rejected — the window expired and the slash
        executed, so the appeal is moot.
        """
        open_rows = list(
            self.session.exec(
                select(PendingBondSlash).where(
                    col(PendingBondSlash.bond_id) == row.bond_id,
                    col(PendingBondSlash.status).in_(
                        [PendingBondSlashStatus.PENDING.value, PendingBondSlashStatus.EXECUTING.value]
                    ),
                )
            ).all()
        )
        if open_rows:
            return
        bond = self._bond_for_pending(row)
        if bond is None:
            return
        meta = bond.meta or {}
        event_id = meta.get("suspension_event_id")
        if meta.get("suspended_by") != _AUTO_SLASH_SUSPENDED_BY or not event_id:
            return
        resolved_meta = {key: value for key, value in meta.items() if key != "suspension_event_id"}
        if not stage_bond_projection(self.session, bond, meta=resolved_meta):
            self.session.rollback()
            logger.error(
                "Pending slash %s executed but the suspension lift CAS failed for bond %s; retry manually",
                row.id,
                row.bond_id,
            )
            return
        from ...governance.domain.slash_appeal import SlashAppeal, SlashAppealStatus

        self.session.execute(
            sa_update(SlashAppeal)
            .where(col(SlashAppeal.bond_id) == row.bond_id)
            .where(col(SlashAppeal.slash_event_id) == event_id)
            .where(col(SlashAppeal.status).in_([SlashAppealStatus.SUBMITTED.value, SlashAppealStatus.UNDER_REVIEW.value]))
            .values(
                status=SlashAppealStatus.REJECTED.value,
                reviewer_notes="window expired; slash executed",
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        self.session.commit()
        logger.info(
            "Pending slash %s executed; lifted auto-slash suspension %s on bond %s and closed bound appeals",
            row.id,
            event_id,
            row.bond_id,
        )

    def _apply_confirmed_bond_write(self, row: PendingBondSlash, tx_hash: str) -> bool:
        """#5045: decrement the off-chain bond book for a chain-confirmed slash.

        Runs at confirmation time — never at submit — so the book only ever
        mirrors burns the chain actually applied. Reads the bond fresh and
        compare-and-swaps against that snapshot with a bounded retry: the
        detection-time snapshot the inline path used is meaningless minutes
        later, and compound siblings may legitimately have moved the row in
        between (each confirmation decrements its own amount). A write that
        still fails is logged loudly and the row executes anyway — the chain
        is authoritative; the book catching up is bookkeeping, not a reason
        to deny a confirmed burn."""
        condition = SlashingCondition(row.condition)
        for _attempt in range(3):
            bond = self._bond_for_pending(row)
            if bond is None:
                logger.error(
                    "Chain-confirmed slash %s for job %s has no local bond row %s; book not updated",
                    tx_hash,
                    row.job_id,
                    row.bond_id,
                )
                return False
            slash_amount_units = min(row.slash_amount_units, ait_to_units(bond.amount))
            new_amount = bond.amount - units_to_ait(slash_amount_units)
            if new_amount <= 0:
                status = ProviderBondStatus.LIQUIDATED
            else:
                floor = _default_bond_min_amount()
                required = bond.required_amount if bond.required_amount and bond.required_amount > 0 else floor
                status = ProviderBondStatus.ACTIVE if new_amount >= required else ProviderBondStatus.SHORTFALL
            slash_meta: dict[str, Any] = {
                "slash_condition": condition.value,
                "slash_evidence": row.evidence,
                "slash_amount": str(units_to_ait(slash_amount_units)),
                "slash_amount_units": str(slash_amount_units),
                "slash_tx_hash": tx_hash,
                "slash_job_id": row.job_id,
                "slashed_at": datetime.now(UTC).isoformat(),
            }
            if condition == SlashingCondition.DOWNTIME:
                slash_meta["last_downtime_slash_at"] = slash_meta["slashed_at"]
                slash_meta["last_downtime_slash_job_id"] = row.job_id
            merged_meta = {**(bond.meta or {}), **slash_meta}
            applied = apply_bond_slash_cas(
                self.session,
                bond.id,
                expected_amount=bond.amount,
                expected_updated_at=bond.updated_at,
                new_amount=new_amount,
                status=status,
                meta=merged_meta,
            )
            if applied is not None:
                logger.info(
                    "Bond %s slash booked for chain-confirmed tx %s: amount=%s job=%s",
                    row.bond_id,
                    tx_hash,
                    slash_amount_units,
                    row.job_id,
                )
                return True
            # sync Session (sqlmodel)
            self.session.expire(bond)  # ratchet: unawaited-async — drop the stale snapshot before the retry re-reads
        logger.error(
            "Chain-confirmed slash %s for job %s could not update the bond book %s after retries; "
            "the chain burn is real and the local row is stale — operator reconciliation needed",
            tx_hash,
            row.job_id,
            row.bond_id,
        )
        return False

    def _sealed_tx_positions(self, tx_hashes: list[str]) -> dict[str, tuple[int, int] | None]:
        """#5193: point-read the seal positions ``(block_height, transaction_id)``
        of the given txs by hash. An unfetchable or unsealed tx maps to None —
        the verdict treats it as unreadable and never guesses."""
        positions: dict[str, tuple[int, int] | None] = {}
        wanted = [h for h in dict.fromkeys(tx_hashes) if h]
        if not wanted:
            return positions
        try:
            client = AITBCHTTPClient(timeout=5.0)
        except (AITBCError, AttributeError, TypeError, ValueError):
            return dict.fromkeys(wanted)
        for tx_hash in wanted:
            pos: tuple[int, int] | None = None
            try:
                body = client.get(f"{self.blockchain_rpc_url}/rpc/transaction/{tx_hash}", params={"chain_id": self.chain_id})
                if isinstance(body, dict):
                    height = body.get("block_height")
                    tx_id = body.get("transaction_id")
                    if (
                        isinstance(height, int)
                        and not isinstance(height, bool)
                        and isinstance(tx_id, int)
                        and not isinstance(tx_id, bool)
                    ):
                        pos = (height, tx_id)
            except (AITBCError, AttributeError, TypeError, ValueError):
                pos = None
            positions[tx_hash] = pos
        return positions

    @staticmethod
    def _overwrite_ordering_verdict(
        status: str,
        amount_units: int | None,
        recorded: str,
        released_hash: str,
        sealed_before: Any,
        positions: dict[str, tuple[int, int] | None],
    ) -> str | None:
        """The two overwrite families decided by seal ordering; ``None``
        when the shape is none of them and the caller falls back to the
        bond-level heuristic."""
        if status == "released" or released_hash:
            if not released_hash:
                return "inconclusive"
            release_before = sealed_before(positions.get(released_hash))
            if release_before is None:
                return "inconclusive"
            # A release applies only to an ACTIVE bond. Release before ours:
            # inactive at our apply — moot. Release after ours: the bond was
            # active continuously past our apply, so ours burned.
            return "moot" if release_before else "landed"
        if status == "slashed" or (amount_units == 0 and recorded):
            # Zeroed. The recorded hash is the last successful slash — after
            # the zeroing no further slash can apply, so it IS the zeroing
            # one. Sealed before ours the bond was already inactive at our
            # apply (moot); sealed after, the overwrite proves the bond
            # survived our apply — we burned.
            if not recorded:
                return "inconclusive"
            zeroing_before = sealed_before(positions.get(recorded))
            if zeroing_before is None:
                return "inconclusive"
            return "moot" if zeroing_before else "landed"
        return None

    @staticmethod
    def _own_tx_burn_verdict(
        chain: Any, row: PendingBondSlash, own_hash: str, positions: dict[str, tuple[int, int] | None]
    ) -> str:
        """#5193: did THIS row's own sealed slash tx burn, decided by seal ordering.

        ``positions`` maps tx_hash → ``(block_height, transaction_id)`` for the
        row's own tx, the bond-recorded slash and the release tx; a missing or
        None entry means the position could not be read. The chain facts the
        verdict rests on:

        - the effect handler writes ``slashed_tx_hash`` only when a burn truly
          applies, to a bond it selected ``status == "active"``;
        - a bond never leaves the zeroed/slashed state, and a release can only
          apply to an active bond — so a release sealing AFTER our tx proves
          the bond was continuously active past our apply, and a bond still
          active-positive now was active-positive at every earlier moment.

        ``landed`` — ours burned; ``moot`` — the bond was already inactive at
        our apply, nothing could burn; ``inconclusive`` — the decisive
        ordering cannot be read, and 'cannot tell' never guesses.
        """
        if not isinstance(chain, dict) or chain.get("success") is not True:
            return "inconclusive"
        own_pos = positions.get(own_hash)

        def _sealed_before(other_pos: tuple[int, int] | None) -> bool | None:
            """True when the other tx sealed strictly before ours — block
            height first, transaction id (apply order) inside one block.
            None when either position is unreadable."""
            if other_pos is None or own_pos is None:
                return None
            if other_pos[0] != own_pos[0]:
                return other_pos[0] < own_pos[0]
            if other_pos[1] == own_pos[1]:
                return None
            return other_pos[1] < own_pos[1]

        recorded = str(chain.get("slashed_tx_hash") or "")
        if recorded and recorded == own_hash:
            # The handler only writes the hash on a true burn — this evidence
            # needs no ordering at all.
            return "landed"
        status = str(chain.get("status") or "")
        amount = chain.get("amount")
        amount_units = amount if isinstance(amount, int) and not isinstance(amount, bool) else None
        released_hash = str(chain.get("released_tx_hash") or "")
        # The two shapes where bond state alone cannot attribute our burn —
        # a release or a zeroing overwrite erases the amount evidence — are
        # decided by seal ordering, and ordering shapes NEVER fall through
        # to the bond-level heuristic: it cannot read them and must not guess.
        overwrite = BondSlashingService._overwrite_ordering_verdict(
            status, amount_units, recorded, released_hash, _sealed_before, positions
        )
        if overwrite is not None:
            return overwrite
        # Every other shape keeps the established #5139/#4447 heuristic
        # verdict — active-positive bonds, amount drops, legacy untagged
        # evidence. The ordering castle does not reach where bond state can
        # still speak for itself.
        return "landed" if BondSlashingService._chain_shows_slash(chain, row, own_hash=own_hash) else "moot"

    def _sealed_own_verdict(self, chain: Any, row: PendingBondSlash, scan_own: str, positions: dict | None = None) -> str:
        """#5139 verdict for a row whose own tagged tx sealed confirmed.

        Sealed-confirmed is not itself the burn — when the bond is unknown,
        released, or used up at apply time the chain effect handler skips
        the burn, yet fee+nonce still seal the tx 'confirmed'. ``landed``
        only when the chain bond shows the effect; ``moot`` when a readable
        bond carries no effect evidence; ``skipped`` when the point-read
        cannot tell — 'cannot tell' must not guess in either direction.
        """
        if not isinstance(chain, dict) or chain.get("success") is not True:
            logger.info(
                "Pending slash %s sealed but the bond point-read is inconclusive; staying executing",
                row.id,
            )
            return "skipped"
        verdict = self._own_tx_burn_verdict(chain, row, scan_own, positions or {})
        if verdict == "inconclusive":
            logger.info(
                "Pending slash %s sealed but the burn ordering is inconclusive; staying executing",
                row.id,
            )
            return "skipped"
        return verdict

    def _finish_moot_reclaim(self, row: PendingBondSlash, observed: str) -> str:
        """Terminal moot write for a slash that sealed without effect: the
        row ends CANCELLED — never executed, no bond write — with the
        effectless tx hash preserved as evidence."""
        now = utcnow()
        result = self.session.execute(
            sa_update(PendingBondSlash)
            .where(col(PendingBondSlash.id) == row.id)
            .where(col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTING.value)
            .values(
                status=PendingBondSlashStatus.CANCELLED.value,
                submitted_tx_hash=observed or row.submitted_tx_hash,
                claimed_at=None,
                last_error="sealed confirmed without bond effect — moot",
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) != 1:
            return "skipped"
        # sync Session (sqlmodel)
        self.session.commit()  # ratchet: unawaited-async
        logger.warning(
            "Pending slash %s sealed as %s but the chain bond shows no burn — moot, no bond write",
            row.id,
            observed,
        )
        return "moot"

    def _finish_executed_reclaim(self, row: PendingBondSlash, observed: str) -> str:
        """Terminal EXECUTED write for a slash whose effect the chain bond
        shows: the CAS transition, then the #5045 bond write — the book
        moves only here, at chain-confirmed execution, never at submit.
        Failure is loud but not blocking: the chain burn is authoritative
        either way."""
        now = utcnow()
        result = self.session.execute(
            sa_update(PendingBondSlash)
            .where(col(PendingBondSlash.id) == row.id)
            .where(col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTING.value)
            .values(
                status=PendingBondSlashStatus.EXECUTED.value,
                submitted_tx_hash=observed or row.submitted_tx_hash,
                claimed_at=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) != 1:
            return "skipped"
        # sync Session (sqlmodel)
        self.session.refresh(row)  # ratchet: unawaited-async
        self._apply_confirmed_bond_write(row, observed or row.submitted_tx_hash)
        # sync Session (sqlmodel)
        self.session.commit()  # ratchet: unawaited-async
        self._post_execute_pending(row)
        logger.info("Pending slash %s reconciled as executed from chain state (tx %s)", row.id, observed)
        return "reconciled"

    def _return_reclaim_to_pending(self, row: PendingBondSlash) -> str:
        """Back to PENDING for a fresh submit: the row's own tx neither
        sealed nor sits in the mempool, so nothing of it can still land."""
        now = utcnow()
        result = self.session.execute(
            sa_update(PendingBondSlash)
            .where(col(PendingBondSlash.id) == row.id)
            .where(col(PendingBondSlash.status) == PendingBondSlashStatus.EXECUTING.value)
            .values(status=PendingBondSlashStatus.PENDING.value, claimed_at=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) == 1:
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async
            return "retried"
        return "skipped"

    _BOND_READ_MARKER = "bondread-inconclusive since "

    def _bond_read_alert_seconds(self) -> int:
        return _env_int("BOND_SLASH_BOND_READ_ALERT_SECONDS", 7200)

    def _clear_bond_read_marker(self, row: PendingBondSlash) -> None:
        """#5273: the read answered — the continuous-inability measurement is
        over. The marker (and its once-alerted suffix) clears so a later,
        unrelated outage starts a fresh clock instead of paging at once."""
        if self._BOND_READ_MARKER not in (row.last_error or ""):
            return
        result = self.session.execute(
            sa_update(PendingBondSlash)
            .where(col(PendingBondSlash.id) == row.id)
            .values(last_error="", updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        if getattr(result, "rowcount", 0) == 1:
            # sync Session (sqlmodel)
            self.session.commit()  # ratchet: unawaited-async

    def _bond_read_inconclusive(self, row: PendingBondSlash, exc: BaseException) -> str:
        """#5193 case 3: a bond the node cannot answer must not spin silently
        forever. The first inconclusive read stamps a persistent since-marker
        into ``last_error``; once the marker outlives the alert horizon the row
        surfaces once at critical level — an operator decision — and keeps
        executing. Never terminal on a guess: the burn question is unanswered,
        not answered no."""
        now = utcnow()
        existing = row.last_error or ""
        marker_at = existing.find(self._BOND_READ_MARKER)
        if marker_at < 0:
            stamp = f"{self._BOND_READ_MARKER}{now.isoformat()}: {type(exc).__name__} {exc}"[:500]
            result = self.session.execute(
                sa_update(PendingBondSlash)
                .where(col(PendingBondSlash.id) == row.id)
                .values(last_error=stamp, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0) == 1:
                # sync Session (sqlmodel)
                self.session.commit()  # ratchet: unawaited-async
            return "skipped"
        try:
            since_raw = existing[marker_at + len(self._BOND_READ_MARKER) :].split(": ", 1)[0].strip()
            since = datetime.fromisoformat(since_raw)
            if since.tzinfo is not None:
                since = since.astimezone(UTC).replace(tzinfo=None)
        except (ValueError, IndexError):
            since = now  # unparseable marker — restart the clock rather than alert on garbage
        age = (now - since).total_seconds()
        if age >= self._bond_read_alert_seconds() and "alerted" not in existing:
            logger.critical(
                "Pending slash %s (bond %s, job %s): the chain bond point-read has been inconclusive for "
                "%ds — the row cannot confirm or rule out a real burn. Operator reconciliation needed.",
                row.id,
                row.bond_id,
                row.job_id,
                int(age),
            )
            result = self.session.execute(
                sa_update(PendingBondSlash)
                .where(col(PendingBondSlash.id) == row.id)
                .values(last_error=(existing + " | alerted")[:500], updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0) == 1:
                # sync Session (sqlmodel)
                self.session.commit()  # ratchet: unawaited-async
        return "skipped"

    async def _evaluate_slash_scan(self, row: PendingBondSlash, scan: dict[str, Any]) -> str | None:
        """Evaluate one sealed-scan result; ``None`` when nothing in it
        settles the row and the caller continues the recovery sequence.

        The chain bond point-read happens HERE — after the scan that found
        the tx — never at the top of the reclaim: a read taken before the
        scan can predate the sealing block, show no burn, and false-moot a
        slash that really burned (#5140 staleness race)."""
        scan_own = str(scan.get("own_hash") or "")
        untagged = bool(scan.get("untagged_for_bond"))
        if not scan_own and not untagged:
            return None
        from ...blockchain.services.blockchain import BlockchainService

        try:
            chain = await run_in_threadpool(BlockchainService().get_bond, row.bond_id)
        except _OPS_ERRORS as e:
            logger.warning("Chain point-read failed reconciling pending slash %s: %s", row.id, e)
            return self._bond_read_inconclusive(row, e)
        self._clear_bond_read_marker(row)
        if scan_own:
            # #5193: the row's own sealed tx decides, by seal ordering. Gather
            # the positions of every tx the verdict may need — ours, the
            # bond-recorded slash, the release — in one pass.
            pos_hashes = [scan_own]
            if isinstance(chain, dict):
                for key in ("slashed_tx_hash", "released_tx_hash"):
                    h = str(chain.get(key) or "")
                    if h:
                        pos_hashes.append(h)
            positions = await run_in_threadpool(self._sealed_tx_positions, pos_hashes)
            verdict = self._sealed_own_verdict(chain, row, scan_own, positions)
            if verdict == "skipped":
                return "skipped"
            if verdict == "moot":
                return self._finish_moot_reclaim(row, scan_own)
            return self._finish_executed_reclaim(row, scan_own)
        # #4447: the bond-level heuristics in _chain_shows_slash (amount
        # drop, recorded slash hash) are satisfied by ANY slash on the bond —
        # a 10% downtime sibling landing after this row's ambiguous 50%
        # fraud submit used to mark the fraud row EXECUTED though its own
        # tx never reached the chain. The heuristic survives only when an
        # UNTAGGED legacy tx could be this row's.
        if self._chain_shows_slash(chain, row):
            observed = str(chain.get("slashed_tx_hash") or "") if isinstance(chain, dict) else ""
            return self._finish_executed_reclaim(row, observed)
        return None

    async def _reclaim_stale_executing(self, row: PendingBondSlash) -> str:
        """Confirm or recover an executing row from chain truth. Serves both
        halves of the row's life: the #5045 confirmation pass (submit finished,
        hash recorded — EXECUTED only once the chain shows the effect) and the
        crash reclaim (claimed stale mid-flight).

        #5140: the recovery order is scan → mempool → scan again. A block
        stored between the first scan and the mempool read otherwise hides
        the tx from both, the row returns to PENDING, and the same pass
        sends the same slash again — the chain does not dedupe on
        ``pending_id``, so both burns apply. No resubmit happens while the
        first send may be sealed: the second scan after the empty mempool
        is what proves it never landed."""
        scan = await run_in_threadpool(self._sealed_slash_scan, row)
        if scan is None:
            logger.info(
                "Pending slash %s sealed-tx scan inconclusive; staying executing for the next reclaim",
                row.id,
            )
            return "skipped"
        outcome = await self._evaluate_slash_scan(row, scan)
        if outcome is not None:
            return outcome
        # The scan shows nothing sealed — but an ambiguous submit's tx may
        # still sit in the mempool and land later. The payload's pending_id
        # is the per-violation identity: only THIS row's in-flight tx keeps
        # the row executing (#4207); anything else is safe to resubmit.
        if await run_in_threadpool(self._mempool_shows_pending_slash, row):
            logger.info(
                "Pending slash %s still in mempool unsealed; staying executing for the next reclaim",
                row.id,
            )
            return "skipped"
        # #5140: scan once more before any resubmit — the sealing block may
        # have been stored between the first scan and the mempool read, and
        # a second send of the same slash burns twice.
        scan2 = await run_in_threadpool(self._sealed_slash_scan, row)
        if scan2 is None:
            logger.info(
                "Pending slash %s sealed-tx rescan inconclusive; staying executing for the next reclaim",
                row.id,
            )
            return "skipped"
        outcome = await self._evaluate_slash_scan(row, scan2)
        if outcome is not None:
            return outcome
        # The submit provably never landed — safe to resubmit.
        return self._return_reclaim_to_pending(row)

    def _sealed_slash_scan(self, row: PendingBondSlash) -> dict[str, Any] | None:
        """Scan the slash authority's sealed ``BOND_SLASH`` txs for THIS row.

        Returns ``{"own_hash": str | None, "untagged_for_bond": bool}`` —
        ``own_hash`` is the tx_hash of a sealed tx whose payload carries
        this row's ``pending_id`` (#4207 per-violation identity); a sibling
        row's tagged tx never satisfies it. ``untagged_for_bond`` marks a
        sealed tx with no ``pending_id`` that matches this row's bond (and
        amount when computable) — the only shape the legacy amount-drop
        heuristic may still claim. ``None`` means "cannot tell" (probe
        failure or the page cap): the caller keeps the row executing
        rather than resubmit on a guess.

        #4463: pages newest-first with ``before_id`` until the row's own tx
        is found, history is exhausted (short page), or the page reaches
        txs older than the row's first submit — a full first page alone is
        no longer inconclusive once the authority has >= LIMIT slash txs.
        """
        horizon = row.created_at - _SEALED_SLASH_SCAN_CLOCK_SKEW if row.created_at else None
        expected_amount = row.slash_amount_units or None
        untagged_for_bond = False
        before_id: int | None = None
        try:
            client = AITBCHTTPClient(timeout=5.0)
        except (AITBCError, AttributeError, TypeError, ValueError) as e:
            logger.warning("Sealed slash scan failed reconciling pending slash %s: %s", row.id, e)
            return None
        for _page in range(_SEALED_SLASH_SCAN_MAX_PAGES):
            page = self._sealed_slash_page(client, row, before_id)
            if page is None:
                return None
            if not page:
                break
            own_hit, untagged_hit, reached_horizon, lowest_id = self._sealed_slash_page_hits(
                page, row, expected_amount, horizon
            )
            if own_hit is not None:
                return {"own_hash": own_hit, "untagged_for_bond": untagged_for_bond or untagged_hit}
            untagged_for_bond = untagged_for_bond or untagged_hit
            if reached_horizon or len(page) < _SEALED_SLASH_SCAN_LIMIT:
                break
            if lowest_id is None:
                # Full page with no transaction_id cursor — cannot page
                # further, so the scan stays inconclusive.
                return None
            before_id = lowest_id
        else:
            return None
        return {"own_hash": None, "untagged_for_bond": untagged_for_bond}

    def _sealed_slash_page_hits(
        self,
        page: list[Any],
        row: PendingBondSlash,
        expected_amount: int | None,
        horizon: datetime | None,
    ) -> tuple[str | None, bool, bool, int | None]:
        """Classify one page of sealed ``BOND_SLASH`` txs for ``row``.

        Returns ``(own_hash, untagged_for_bond, reached_horizon, lowest_id)``:
        the first own-tagged tx_hash (scan stops there — it is definitive),
        whether any untagged legacy tx matched, whether the page reached
        txs older than the row's first submit, and the lowest
        ``transaction_id`` seen (the ``before_id`` cursor for the next
        page). Newest-first ordering makes the horizon check safe: the
        first too-old tx ends this row's searchable history.
        """
        own_hash: str | None = None
        untagged_for_bond = False
        reached_horizon = False
        lowest_id: int | None = None
        for tx in page:
            if not isinstance(tx, dict):
                continue
            tx_id = tx.get("transaction_id")
            if isinstance(tx_id, int) and (lowest_id is None or tx_id < lowest_id):
                lowest_id = tx_id
            created = _tx_created_naive(tx)
            # Newest-first ordering: the first tx older than the row's
            # first submit ends the scan — this row's tx cannot be
            # deeper, and older untagged txs predate the row itself.
            if horizon is not None and created is not None and created < horizon:
                reached_horizon = True
                break
            match = _sealed_slash_tx_match(tx, row, expected_amount)
            if match == "own" and own_hash is None:
                own_hash = str(tx.get("tx_hash") or "") or None
            elif match == "untagged":
                untagged_for_bond = True
            if own_hash is not None:
                break
        return own_hash, untagged_for_bond, reached_horizon, lowest_id

    def _sealed_slash_page(self, client: AITBCHTTPClient, row: PendingBondSlash, before_id: int | None) -> list[Any] | None:
        """One newest-first page of the authority's sealed ``BOND_SLASH``
        txs. ``None`` on probe failure or a non-list body — 'cannot tell'."""
        params: dict[str, Any] = {
            "chain_id": self.chain_id,
            "transaction_type": "BOND_SLASH",
            "sender": self.slash_authority,
            "limit": _SEALED_SLASH_SCAN_LIMIT,
        }
        if before_id is not None:
            params["before_id"] = before_id
        try:
            # /rpc/transactions answers a bare list — get_json, not get
            # (which raises TypeError on array bodies).
            txs = client.get_json(f"{self.blockchain_rpc_url}/rpc/transactions", params=params)
        except (AITBCError, AttributeError, TypeError, ValueError) as e:
            logger.warning("Sealed slash scan failed reconciling pending slash %s: %s", row.id, e)
            return None
        return txs if isinstance(txs, list) else None

    def _mempool_shows_pending_slash(self, row: PendingBondSlash) -> bool:
        """True when the signer's mempool still holds THIS row's BOND_SLASH.

        ``pending_id`` in the tx payload is the per-violation identity
        (#4207) — compound rows on one bond cannot be confused. Rows whose
        tx predates the tag fall back to bond_id+amount matching (the
        documented compound-row approximation). A probe failure returns
        True: 'cannot tell' must not resubmit — the row stays executing
        for the next reclaim.
        """
        try:
            client = AITBCHTTPClient(timeout=5.0)
            r = client.get(
                f"{self.blockchain_rpc_url}/rpc/mempool",
                params={
                    "chain_id": self.chain_id,
                    "limit": _MEMPOOL_PROBE_LIMIT,
                    "sender": self.slash_authority,
                },
            )
        except (AITBCError, AttributeError, TypeError, ValueError) as e:
            logger.warning("Mempool probe failed reconciling pending slash %s: %s", row.id, e)
            return True
        txs = r.get("transactions") if isinstance(r, dict) else None
        # #4562: completeness comes from the pre-eviction metadata, not the
        # post-eviction page length — a raw window truncated at the cap can
        # shrink below it after sealed-entry eviction and hide this row's tx.
        # raw_window_truncated other than exactly False (truncated, or
        # missing on older nodes) means 'cannot tell' — must not resubmit.
        if not isinstance(txs, list) or r.get("raw_window_truncated") is not False:
            return True
        expected_amount = row.slash_amount_units or None
        for tx in txs or []:
            if not isinstance(tx, dict) or tx.get("type") != "BOND_SLASH":
                continue
            sender = str(tx.get("from") or tx.get("sender") or "").lower()
            if sender != str(self.slash_authority).lower():
                continue
            payload = tx.get("payload") or {}
            tag = str(payload.get("pending_id") or "")
            if tag:
                if tag == row.id:
                    return True
                continue
            # Untagged legacy tx: bond + slash amount is the best identity.
            if (
                str(payload.get("bond_id") or "") == row.bond_id
                and expected_amount is not None
                and payload.get("amount") == expected_amount
            ):
                return True
        return False

    @staticmethod
    def _chain_shows_slash(chain: Any, row: PendingBondSlash, own_hash: str = "") -> bool:
        """Heuristic: did THIS bond's slash land on-chain?

        ``status == "slashed"`` is definitive; otherwise a recorded
        ``slashed_tx_hash`` or a chain amount below the detection snapshot
        counts. Compound rows share a bond, so a sibling's slash can satisfy
        this — acceptable per the ratified design (the bond was slashed; the
        row's own submit is then moot) and documented here.
        """
        if not isinstance(chain, dict) or chain.get("success") is not True:
            return False
        if chain.get("status") == "slashed":
            return True
        slash_hash = str(chain.get("slashed_tx_hash") or "")
        if own_hash and slash_hash == own_hash:
            # #5139: the chain effect handler sets slashed_tx_hash only when
            # a burn truly applies — a match with this row's own tx is
            # definitive even if a later release zeroed the amount.
            return True
        amount = chain.get("amount")
        amount_units = amount if isinstance(amount, int) and not isinstance(amount, bool) else None
        dropped = amount_units is not None and row.pre_slash_amount_units > 0 and amount_units < row.pre_slash_amount_units
        # #5139: a release zeroes the amount without burning anything — the
        # drop is burn evidence only while the bond is unreleased.
        if dropped and chain.get("status") != "released":
            return True
        # A recorded slash hash with an unreadable amount still counts as
        # landed; with a readable amount it must accompany the drop above.
        return bool(slash_hash) and amount_units is None
