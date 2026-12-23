"""Escrow refund relay service (ESCROW-REFUND-1).

Relays an escrow refund trigger to the settlement-capable chain RPC from
inside the coordinator's network position, mirroring
:mod:`escrow_release_relay`. The chain route
``POST /rpc/escrow/{job_id}/refund`` carries no caller signature — the
node signs the refund with its own settlement key and pays only the
escrow's recorded buyer — and since #1917 it additionally requires the
settlement credential as ``X-Settlement-Key`` on top of ``X-API-Key``;
this service forwards ``blockchain_rpc_settlement_api_key`` as that
header. The JWT boundary here is what keeps refund
authority scoped: the escrow's on-chain ``buyer`` must equal the wallet
bound to the JWT subject (admin exempt).

Phase-2 scope (#3979, director ruling): coordinator-minted jobs are
gated on the ``job`` row — terminal-unpaid (FAILED/CANCELED/EXPIRED, or
past ``expires_at`` for a still-open QUEUED/RUNNING job); COMPLETED is
never refundable. A missing row means a market-minted escrow, which is
refundable in the custody-safe case only: the buyer binding matched the
on-chain row (checked before the gate), the escrow is still locked, and
its ``expires_at`` has passed — a live hire can never be clawed back
mid-job. Legacy rows without ``expires_at`` fail closed onto the
settlement-node/operator path. A sealed on-chain
``software_job``/``completed`` record contradicting either evidence
fails closed, as does a failed lookup.

The relay sends no ``amount``: the chain refunds locked minus
already-released legs, clamped to the sealed lock.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import Depends, HTTPException, status
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from sqlmodel import Session, col, select, update

from aitbc.network import AsyncAITBCHTTPClient
from aitbc_shared import JobPayment

from ....custom_types import JobState
from ....storage import get_session
from ....utils.client_resolver import resolve_client
from ....config import settings
from ...infrastructure.domain.job import Job
from ..acceptance import REFUNDABLE_STATES
from ..domain.escrow_refund_relay import EscrowRefundRelay
from .escrow_relay import EscrowRelayService
from .payments import _find_http_status_error

logger = logging.getLogger(__name__)

# Bounded wait for an admitted-but-unsealed refund leg (#4861): the
# escrow row promotes to refunded once the leg seals, so the relay polls
# briefly for the settled answer instead of reporting pending
# immediately — the same contract as the release relay's #4856 wait.
_REFUND_SETTLE_WAIT_SECONDS = 20.0
_REFUND_SETTLE_POLL_SECONDS = 2.0

# Refund reasons the relay forwards verbatim to the chain.
REFUND_REASONS = frozenset({"buyer_requested", "job_failed", "timeout", "expired"})

# Coordinator job states in which the lock may be refunded at once. COMPLETED
# is deliberately absent: a finished job's escrow is released, never refunded.
_TERMINAL_UNPAID_STATES = frozenset({"FAILED", "CANCELED", "EXPIRED"})


def _chain_detail(exc: BaseException, fallback: str) -> tuple[int | None, Any]:
    """Extract (status_code, detail) from a wrapped chain HTTP error."""
    status_error = _find_http_status_error(exc)
    if status_error is None:
        return None, fallback
    detail: Any = fallback
    try:
        resp_body = status_error.response.json()
        if isinstance(resp_body, dict) and isinstance(resp_body.get("detail"), str):
            detail = resp_body["detail"]
    except ValueError:
        pass
    return status_error.response.status_code, detail


def _to_utc(dt: datetime | None) -> datetime | None:
    """Normalize a possibly-naive stored datetime to UTC for comparison."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class EscrowRefundRelayService(EscrowRelayService):
    """Relay escrow refund triggers to the chain RPC.

    Inherits the wallet-binding and buyer-binding checks from
    :class:`EscrowRelayService`; the dedup shape (job_id, no signed
    payload) matches the release relay.
    """

    def __init__(self, session: Annotated[Session, Depends(get_session)]):
        super().__init__(session)

    async def _fetch_escrow(self, client: AsyncAITBCHTTPClient, job_id: str) -> dict[str, Any]:
        """Read the escrow row from the chain; 404s pass through."""
        try:
            escrow = await client.get(f"{self.blockchain_rpc_url}/rpc/escrow/{job_id}")
        except Exception as exc:
            code, detail = _chain_detail(exc, "the escrow lookup failed on the settlement node")
            if code is not None and 400 <= code < 500:
                raise HTTPException(status_code=code, detail=detail) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the escrow refund relay could not reach the settlement node; the request can be retried",
            ) from exc
        if not isinstance(escrow, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the settlement node returned an unexpected escrow payload",
            )
        return escrow

    async def _post_refund(self, client: AsyncAITBCHTTPClient, job_id: str, forward: dict[str, Any]) -> dict[str, Any]:
        """POST the refund to the settlement node; 4xx pass through, else 502."""
        try:
            return await client.post(
                f"{self.blockchain_rpc_url}/rpc/escrow/{job_id}/refund",
                json=forward,
                headers=self._settlement_headers(),
            )
        except Exception as exc:
            code, detail = _chain_detail(exc, "the node refused the escrow refund")
            if code is not None and 400 <= code < 500:
                # Chain 4xx (including the 425 "lock not yet sealed" retryable
                # refusal): the node's message is a domain message safe to
                # pass through at the same status code.
                raise HTTPException(status_code=code, detail=detail) from exc
            # Timeout / 5xx / ambiguous post-send failure: the refund may
            # still have landed — the replay dedup makes a retry safe.
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the escrow refund relay could not reach the settlement node; the request can be retried",
            ) from exc

    async def _check_no_completed_job_record(self, client: AsyncAITBCHTTPClient, job_id: str) -> None:
        """Fail closed if the chain shows a sealed software_job=completed record.

        The coordinator ``job`` row is authoritative for terminal-unpaid
        state, but a buyer-signed on-chain completion record that
        contradicts it means the two evidences disagree — refuse rather
        than refund money the provider may have earned. A lookup failure
        is a refusal too: the check cannot be skipped by knocking out the
        query.
        """
        try:
            # ``/rpc/transactions`` answers a bare list — ``get_json``, not
            # ``get`` (which refuses non-object bodies).
            txs = await client.get_json(
                f"{self.blockchain_rpc_url}/rpc/transactions",
                params={"transaction_type": "GPU_MARKET", "job_id": job_id, "limit": 100},
            )
        except HTTPException:
            raise
        except Exception as exc:
            code, detail = _chain_detail(exc, "the on-chain job-record lookup failed")
            logger.warning(
                "Escrow refund refused: job-record lookup failed for job_id=%s (chain status=%s)",
                job_id,
                code,
            )
            if code is not None and 400 <= code < 500:
                raise HTTPException(status_code=code, detail=detail) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the escrow refund relay could not verify the on-chain job record; the request can be retried",
            ) from exc
        if not isinstance(txs, list):
            logger.warning("Escrow refund refused: unexpected transactions payload for job_id=%s", job_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the settlement node returned an unexpected transactions payload",
            )
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            payload = tx.get("payload") or {}
            if (
                tx.get("block_height") is not None
                and payload.get("action") == "software_job"
                and payload.get("status") == "completed"
            ):
                logger.warning(
                    "Escrow refund refused: sealed software_job=completed record contradicts the job row "
                    "for job_id=%s (tx_hash=%s)",
                    job_id,
                    tx.get("tx_hash"),
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"on-chain record shows job_id={job_id} completed; a completed job is not refundable",
                )

    def _check_market_escrow_refundable(self, job_id: str, escrow: dict[str, Any] | None) -> None:
        """#3979: the custody-safe gate for market-minted escrows (no coordinator job row).

        The buyer binding against the on-chain row already ran before this
        gate, and the caller proved the escrow is neither released nor
        refunded — so the lock is intact. What remains is the anti-clawback
        window: a market escrow becomes refundable through the relay only
        once its ``expires_at`` has passed, the same bound the
        agent-coordinator expire sweep refunds on. A row without
        ``expires_at`` (legacy, pre-contract-state migration) cannot prove
        the window — fail closed onto the settlement-node/operator path
        rather than guessing. The ownership compare is the buyer binding
        itself; there is no client_id row to check here.
        """
        raw_expiry = (escrow or {}).get("expires_at")
        expiry: datetime | None = None
        if isinstance(raw_expiry, str) and raw_expiry:
            try:
                expiry = _to_utc(datetime.fromisoformat(raw_expiry))
            except ValueError:
                expiry = None
        if expiry is None:
            logger.warning("Escrow refund refused: market escrow job_id=%s carries no expires_at; cannot prove expiry", job_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"escrow for job_id={job_id} has no recorded expiry; refund it on the settlement node",
            )
        if expiry > datetime.now(UTC):
            logger.warning(
                "Escrow refund refused: market escrow job_id=%s is locked and not past expires_at (%s)",
                job_id,
                raw_expiry,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"escrow for job_id={job_id} is still within its hire window (expires {raw_expiry}); a live hire is not refundable",
            )

    async def _enforce_job_refundable(
        self, client: AsyncAITBCHTTPClient, canonical_client_id: str, is_admin: bool, job_id: str, escrow: dict[str, Any]
    ) -> None:
        """The binding read plus the job-state gate. #5137: the rental
        recognition reads the signed lock's market_job_id — chain evidence
        the buyer cannot omit. Operators keep the break-glass; the
        buyer-facing path enforces the hire window unconditionally of the
        mirror job's state."""
        market_job_id: str | None = None
        hire_window_open = False
        if not is_admin:
            market_job_id = await self._escrow_lock_market_job_id(client, job_id, escrow)
        if market_job_id:
            hire_window_open = await self._market_hire_window_open(client, market_job_id)
        await run_in_threadpool(
            self._check_job_refundable, canonical_client_id, is_admin, job_id, escrow, bool(market_job_id), hire_window_open
        )

    async def _escrow_lock_market_job_id(
        self, client: AsyncAITBCHTTPClient, job_id: str, escrow: dict[str, Any]
    ) -> str | None:
        """#5137: whether the chain escrow's signed ESCROW_LOCK binds a market job.

        This is the recognition the client cannot leave out: the market
        links the rental through ``market_job_id`` in the signed lock
        (``alias_lock_binds_market_job``), so every real rental carries it
        immutably — whatever the coordinator job payload says, and even
        when no local rows carry any marker. The informal ``source`` mirror
        text is client-shaped and the buyer simply omits it. A lookup
        failure is a refusal, not a pass: the check cannot be skipped by
        knocking out the query. Legacy escrows whose record carries no
        ``lock_tx_hash`` predate the binding and cannot be rentals.
        """
        lock_tx_hash = (escrow or {}).get("lock_tx_hash")
        if not lock_tx_hash:
            return None
        try:
            tx = await client.get(f"{self.blockchain_rpc_url}/rpc/transaction/{lock_tx_hash}")
        except HTTPException:
            raise
        except Exception as exc:
            code, detail = _chain_detail(exc, "the escrow lock lookup failed")
            logger.warning(
                "Escrow refund refused: lock-tx lookup failed for job_id=%s (chain status=%s)",
                job_id,
                code,
            )
            if code is not None and 400 <= code < 500:
                raise HTTPException(status_code=code, detail=detail) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the escrow refund relay could not verify the escrow lock binding; the request can be retried",
            ) from exc
        payload = (tx or {}).get("payload") if isinstance(tx, dict) else None
        if isinstance(payload, dict) and payload.get("market_job_id"):
            return str(payload["market_job_id"])
        return None

    async def _market_hire_window_open(self, client: AsyncAITBCHTTPClient, market_job_id: str) -> bool:
        """#5191: whether the authoritative hire window still runs for a bound rental.

        The mirror job's ``expires_at`` cannot carry the hire length — the
        submit cap clamps every ttl to ``job_ttl_seconds`` (900 s), and the
        buyer-shaped ttl must never be trusted either way: an attacking
        buyer would simply choose a short one. The market service is the
        authority — its job record is the same settlement clock the rental
        sweeper settles on, so the protection window and the settlement
        window cannot diverge by construction. A buyer shaping the market
        record's expiry gains nothing: shorter settles the escrow earlier
        (the provider is paid when confirmed), longer only extends their
        own lockup.

        Failure semantics follow the relay doctrine — a lookup that cannot
        prove the hire ended is a refusal, never a pass:

        - unreachable/unparseable market → 502 (retryable), no chain call;
        - a bound job the market has never heard of (404) → no rental ever
          existed, so there is nothing to protect — ordinary rules apply;
        - a record without ``expires_at`` cannot prove the hire end → 409.
        """
        url = f"{settings.market_api_url.rstrip('/')}/v1/market/jobs/{market_job_id}"
        try:
            record = await client.get(url)
        except HTTPException:
            raise
        except Exception as exc:
            status_error = _find_http_status_error(exc)
            if status_error is not None and status_error.response.status_code == 404:
                return False
            logger.warning(
                "Escrow refund refused: market lookup for rental %s failed (%s); cannot prove the hire ended",
                market_job_id,
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the escrow refund relay could not verify the rental's hire window with the market service; the request can be retried",
            ) from exc
        if not isinstance(record, dict) or record.get("error"):
            logger.warning("Escrow refund refused: market lookup for rental %s returned an unexpected payload", market_job_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="the market service returned an unexpected rental payload; the request can be retried",
            )
        raw_expiry = record.get("expires_at")
        expiry: datetime | None = None
        if isinstance(raw_expiry, str) and raw_expiry:
            try:
                expiry = _to_utc(datetime.fromisoformat(raw_expiry))
            except ValueError:
                expiry = None
        if expiry is None:
            logger.warning(
                "Escrow refund refused: market rental %s carries no usable expires_at; cannot prove the hire ended",
                market_job_id,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"the market record for rental {market_job_id} carries no hire end; the hire window cannot be proven over",
            )
        protected_until = expiry.timestamp() + settings.rental_settle_margin_seconds
        if protected_until > datetime.now(UTC).timestamp():
            logger.warning(
                "Escrow refund refused: rental %s is within its hire window (market expires %s + settle margin)",
                market_job_id,
                raw_expiry,
            )
            return True
        return False

    def _check_job_refundable(
        self,
        client_id: str,
        is_admin: bool,
        job_id: str,
        escrow: dict[str, Any] | None = None,
        market_bound: bool = False,
        hire_window_open: bool = False,
    ) -> None:
        """The coordinator job-state gate — phase-1 scope enforcement.

        A missing ``job`` row means the escrow was minted market-side; the
        relay structurally refuses those (they stay settlement-node
        refunds). COMPLETED is never refundable, whatever the clock says.
        A held ``job_payments`` row in released state is secondary evidence
        and refuses; a refunded marker is *not* — the node marks
        ``refunded_at`` at submission and this gate only runs after the
        escrow read proved the chain record is NOT refunded, so a local
        refunded marker here is stale evidence (#3032) and the refund
        re-drives instead of answering success.
        """
        job = self.session.get(Job, job_id)
        if job is None:
            self._check_market_escrow_refundable(job_id, escrow)
            return
        if not is_admin and job.client_id != client_id:
            logger.warning(
                "Escrow refund refused: job_id=%s belongs to a different client (caller=%s)",
                job_id,
                client_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="job does not belong to this credential",
            )

        payment: JobPayment | None = (
            self.session.execute(select(JobPayment).where(JobPayment.job_id == job_id)).scalars().first()
        )
        if payment is not None:
            if payment.status == "released" or payment.released_at is not None:
                logger.warning("Escrow refund refused: job_payments already released for job_id=%s", job_id)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"payment for job_id={job_id} has already been released",
                )
            # #3032: a local refunded marker is deliberately NOT trusted
            # here — this gate only runs after the escrow read proved the
            # chain record is not refunded, so the marker is stale
            # (submission-time write or a dead envelope). It must not answer
            # success; fall through and re-drive the refund.

        if job.state == "COMPLETED":
            logger.warning(
                "Escrow refund refused: COMPLETED job_id=%s is never refundable (client_id=%s)",
                job_id,
                client_id,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"job_id={job_id} is COMPLETED; a completed job is released, not refunded",
            )
        expires_at = _to_utc(job.expires_at)
        within_window = expires_at is None or expires_at > datetime.now(UTC)
        if job.state not in _TERMINAL_UNPAID_STATES:
            # QUEUED/RUNNING (or an unrecognised state): refundable only once
            # the job's own expiry has passed — the same bound the
            # agent-coordinator sweeper refunds on. #5191: a market-bound row
            # is additionally protected for the market's authoritative hire
            # window (measured before this gate) — the capped mirror expiry
            # ends 15 minutes after booking whatever the hire length.
            if within_window or hire_window_open:
                logger.warning(
                    "Escrow refund refused: job_id=%s is %s and not past expires_at (client_id=%s)",
                    job_id,
                    job.state,
                    client_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"job_id={job_id} is {job.state} and has not expired",
                )
        elif market_bound and (hire_window_open or within_window):
            # #5137: a terminal mirror row does not open a market rental.
            # The buyer's cancel-first attack reaches exactly here —
            # CANCELED is terminal-unpaid, so the window check above never
            # runs — yet the hire is still live. The chain-signed
            # market_job_id binding is the recognition the client cannot
            # omit; while the hire window runs, the job row's state is
            # buyer-shaped noise. Past the window the custody-safe expiry
            # refund stays open, as designed. #5191: the window is the
            # market's authoritative hire end plus the settle margin — the
            # mirror job's capped expires_at ends 15 minutes after booking
            # whatever the hire length, and the buyer's own ttl claim could
            # never be trusted either way.
            logger.warning(
                "Escrow refund refused: job_id=%s is %s but market-bound within its hire window (expires %s)",
                job_id,
                job.state,
                expires_at,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"job_id={job_id} binds a market rental still within its hire window; "
                    "rentals settle through the market — cancel the market job or open a dispute there"
                ),
            )

    def _canonical_client_id(self, client_id: str) -> str:
        """Resolve the caller ref to the canonical ``users.id``.

        ``job.client_id`` and ``wallets.user_id`` store canonical ids while
        the JWT ``sub`` may be any client ref (username, wallet address).
        Same normalization ``_require_owned_job`` applies — an unresolvable
        ref falls back to the raw string, which then simply fails the
        ownership compare (#2814).
        """
        try:
            resolved, _ = resolve_client(self.session, client_id, auto_create=False)
            return resolved
        except ValueError:
            return client_id

    @staticmethod
    def _escrow_refunded_on_chain(escrow: dict[str, Any]) -> bool:
        """True only when row-truth fields prove the refund settled.

        Same rule as the release relay's #4856 check: ``refunded_at``,
        ``refund_tx_hash`` and ``status`` are row-sourced (or promoted
        from sealed chain legs on the same read), so they only move on
        proof. A bare ``state == "refunded"`` is not settlement evidence —
        a pre-#4860 node can still serve it from the submit-time contract
        mark while the leg is merely in flight.
        """
        return bool(escrow.get("refunded_at") or escrow.get("refund_tx_hash") or escrow.get("status") == "refunded")

    @staticmethod
    def _chain_refund_inflight(chain_response: Any) -> bool:
        """True for the chain's admitted-but-unsealed answer (#4861)."""
        return isinstance(chain_response, dict) and (
            chain_response.get("inflight") is True or chain_response.get("settlement_status") == "inflight"
        )

    def _stored_result(self, row: EscrowRefundRelay, *, duplicate: bool = True) -> dict[str, Any]:
        return {
            "success": True,
            "contract_id": row.contract_id,
            "tx_hash": row.tx_hash,
            "refund_tx_hash": row.tx_hash,
            "duplicate": duplicate,
        }

    def _insert_or_existing(self, row: EscrowRefundRelay) -> EscrowRefundRelay | None:
        """Insert *row*; on a concurrent duplicate insert return the stored row instead.

        Two simultaneous refunds can both pass the dedup lookup — the loser
        hits the unique job_id index. It must not surface a 500: the stored
        row is the correct replay result.
        """
        self.session.add(row)
        try:
            self.session.commit()
            return None
        except IntegrityError:
            self.session.rollback()
            return (
                self.session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == row.job_id)).scalars().first()
            )

    async def refund(self, client_id: str, is_admin: bool, body: dict[str, Any]) -> dict[str, Any]:
        """Validate, dedup and forward the escrow refund to the chain.

        Returns a dict with ``refund_tx_hash``/``contract_id``/``duplicate``
        (plus any fields the chain reported).
        """
        job_id = body.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="job_id is required",
            )
        reason = body.get("reason") or "buyer_requested"
        if reason not in REFUND_REASONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"reason must be one of {sorted(REFUND_REASONS)}",
            )

        client = AsyncAITBCHTTPClient(timeout=10.0, api_key=self.blockchain_rpc_api_key)

        # Ownership first: the buyer check must run before any dedup or
        # already-refunded return, or a logged-in caller who merely knows a
        # job_id could read that escrow's tx_hash/contract_id. Both binding
        # checks compare against canonical users.id — the JWT sub may be a
        # username or wallet ref (#2814).
        escrow = await self._fetch_escrow(client, job_id)
        buyer = escrow.get("buyer")
        canonical_client_id = await run_in_threadpool(self._canonical_client_id, client_id)
        if not is_admin:
            if not isinstance(buyer, str) or not buyer:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="the settlement node did not report the escrow buyer",
                )
            await run_in_threadpool(self._check_buyer_binding, canonical_client_id, buyer)

        state = escrow.get("state")
        escrow_refunded = state == "refunded" or bool(escrow.get("refunded_at"))
        escrow_released = state == "released" or bool(escrow.get("released_at"))

        # Dedup: a prior relay row with a tx_hash settles the job — return
        # it without a chain call so a replayed request can never
        # double-refund. A hashless row is not proof of settlement and
        # falls through to re-drive (#2814). The escrow state fetched above
        # is the arbiter (#3008): the node marks refunded_at at submission
        # and its sweeper demotes the row when the envelope proves
        # unsealed, so "escrow not refunded" means the stored hash is dead —
        # replaying it would tell the buyer they were refunded while the
        # funds stay locked. Pending and confirmed refunds both read as
        # refunded on the node record, so live dedup is preserved.
        existing: EscrowRefundRelay | None = await run_in_threadpool(
            lambda: self.session.execute(select(EscrowRefundRelay).where(EscrowRefundRelay.job_id == job_id)).scalars().first()
        )
        # #3032: the chain record is authoritative for *which* refund
        # landed — a divergent cached hash is healed, never replayed.
        adopted = await self._adopt_authoritative_hash(job_id, escrow, existing, escrow_refunded=escrow_refunded)
        if adopted is not None:
            return adopted
        replay = self._dedup_replay(existing, escrow_refunded=escrow_refunded)
        if replay is not None:
            return replay
        if existing is not None and existing.tx_hash:
            # Dead stored attempt: clear the hash so the re-drive below
            # records the replacement instead of the _finish_refund
            # concurrent-duplicate branch replaying the dead hash.
            await run_in_threadpool(self._clear_dead_dedup_hash, existing)

        if escrow_refunded:
            # Already refunded on-chain: record (or heal) the outcome and
            # return it — a second refund POST is unnecessary and unsafe.
            return await self._record_settled_refund(client_id, job_id, escrow, existing)
        if escrow_released:
            logger.warning("Escrow refund refused: escrow already released for job_id=%s", job_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Escrow for job_id={job_id} has already been released",
            )

        # Phase-1 gate: coordinator job must exist and be terminal-unpaid;
        # secondary payment evidence; then the on-chain conflict check.
        # #5137: the rental recognition reads the signed lock's market_job_id
        # — chain evidence the buyer cannot omit. Operators keep the
        # break-glass; the buyer-facing path enforces the hire window
        # unconditionally of the mirror job's state.
        await self._enforce_job_refundable(client, canonical_client_id, is_admin, job_id, escrow)
        await self._check_no_completed_job_record(client, job_id)

        # #3067: share refund_payment's transition discipline — cancel a live
        # job BEFORE the irreversible chain refund so a miner completion that
        # already passed its state check loses its CAS. The gate above admits
        # expired QUEUED/RUNNING jobs; canceling them is the point.
        await run_in_threadpool(self._cancel_live_job_for_refund, job_id)

        chain_response = await self._post_refund(client, job_id, {"reason": reason})
        return await self._finish_refund(client, client_id, job_id, reason, chain_response, existing)

    async def _adopt_authoritative_hash(
        self,
        job_id: str,
        escrow: dict[str, Any],
        existing: EscrowRefundRelay | None,
        *,
        escrow_refunded: bool,
    ) -> dict[str, Any] | None:
        """#3032: heal a stale cached hash to the chain's authoritative one.

        When the escrow reads refunded and its ``refund_tx_hash`` names a
        different attempt than the dedup row cached, the cache is stale —
        adopt the chain's hash and return the corrected stored result. No
        second submission: the escrow already reads refunded. Returns None
        when there is nothing to adopt (no row, no cached hash, escrow not
        refunded, hashes agree, or the chain names no hash).
        """
        if existing is None or not existing.tx_hash or not escrow_refunded:
            return None
        authoritative = escrow.get("refund_tx_hash")
        if not authoritative or authoritative == existing.tx_hash:
            return None
        stale = existing.tx_hash
        await run_in_threadpool(
            self._fill_dedup_row,
            existing,
            tx_hash=authoritative,
            contract_id=escrow.get("contract_id") or existing.contract_id,
        )
        logger.warning(
            "Escrow refund relay adopted authoritative hash %s for job_id=%s (cached %s was stale)",
            authoritative,
            job_id,
            stale,
        )
        return self._stored_result(existing)

    @staticmethod
    def _chain_refund_settled(chain_response: Any) -> bool:
        """True only for a chain answer that proves the refund settled.

        ``success: true`` alone is not proof — the dedup row replays
        ``success: true`` forever, so a response without a refund tx hash
        (absent ``success``, ``success: null``, a proxy error body) must
        not become one (#2814, same hardening as #2813).
        """
        return (
            isinstance(chain_response, dict)
            and chain_response.get("success") is True
            and bool(chain_response.get("refund_tx_hash"))
        )

    def _dedup_replay(self, existing: EscrowRefundRelay | None, *, escrow_refunded: bool) -> dict[str, Any] | None:
        """Stored result for a trustworthy dedup row; None means re-drive.

        A row is replayed as-is only when it carries a tx_hash *and* the
        escrow state still backs it — the node's record reads refunded for
        both pending and confirmed refunds, so a live attempt always
        replays (#2814 double-refund guard). When the escrow proves the
        stored attempt dead (apply-rejected, node record corrected back to
        locked) the row falls through to re-drive (#3008). A hashless row
        falls through for the same reason: on a refunded escrow the caller
        heals it from chain state, on an unrefunded one it is a wedge
        recorded before tx_hash verification and the refund re-drives.
        """
        if existing is not None and existing.tx_hash and escrow_refunded:
            return self._stored_result(existing)
        return None

    def _clear_dead_dedup_hash(self, row: EscrowRefundRelay) -> None:
        """Drop a stored tx_hash the escrow state proved dead (#3008).

        The row stays (job_id dedup + audit trail); only the dead hash is
        cleared so ``_finish_refund``'s heal branch records the replacement
        refund instead of its concurrent-duplicate branch replaying the
        corpse.
        """
        dead = row.tx_hash
        row.tx_hash = None
        self.session.add(row)
        self.session.commit()
        logger.warning(
            "Escrow refund relay cleared dead tx_hash %s for job_id=%s; re-driving the refund",
            dead,
            row.job_id,
        )

    def _fill_dedup_row(self, row: EscrowRefundRelay, *, tx_hash: Any, contract_id: Any) -> None:
        """Heal a dedup row recorded without a tx_hash once the refund verifies."""
        row.tx_hash = tx_hash
        row.contract_id = contract_id
        self.session.add(row)
        self.session.commit()

    async def _record_settled_refund(
        self,
        client_id: str,
        job_id: str,
        escrow: dict[str, Any],
        existing: EscrowRefundRelay | None,
        *,
        duplicate: bool = True,
    ) -> dict[str, Any]:
        """Record (or heal) the dedup row for an escrow already refunded on-chain.

        ``duplicate`` marks a true replay — the refund was settled before
        this call drove anything. A call whose own POST is what settled
        reports ``duplicate=False`` (#4861, same ruling as #4856).
        """
        tx_hash = escrow.get("refund_tx_hash")
        contract_id = escrow.get("contract_id")
        if existing is not None:
            await run_in_threadpool(self._fill_dedup_row, existing, tx_hash=tx_hash, contract_id=contract_id)
            return self._stored_result(existing, duplicate=duplicate)
        row = EscrowRefundRelay(client_id=client_id, job_id=job_id, tx_hash=tx_hash, contract_id=contract_id)
        stored = await run_in_threadpool(self._insert_or_existing, row)
        return self._stored_result(stored if stored is not None else row, duplicate=duplicate)

    async def _await_refund_settle(
        self,
        client: AsyncAITBCHTTPClient,
        job_id: str,
        escrow: dict[str, Any],
    ) -> dict[str, Any]:
        """Poll the escrow until the admitted leg seals or the wait bound hits.

        Each GET re-runs the node's settled-row promotion, so the row
        truth fields appear as soon as the leg confirms. Probe failures
        keep the last good read and the wait running; a definitive 4xx
        (escrow gone, released) ends it early.
        """
        deadline = time.monotonic() + _REFUND_SETTLE_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(_REFUND_SETTLE_POLL_SECONDS)
            try:
                escrow = await self._fetch_escrow(client, job_id)
            except HTTPException as exc:
                # _fetch_escrow only raises HTTPException — transport and
                # upstream failures arrive as 502s and keep polling; a
                # definitive 4xx (escrow gone, released) ends the wait.
                if exc.status_code is not None and exc.status_code < 500:
                    break
                logger.debug("refund settle poll failed for job_id=%s: %s", job_id, exc.detail)
            else:
                if self._escrow_refunded_on_chain(escrow):
                    return escrow
        return escrow

    async def _ambiguous_refund_result(
        self,
        client: AsyncAITBCHTTPClient,
        client_id: str,
        job_id: str,
        chain_response: Any,
        existing: EscrowRefundRelay | None,
    ) -> dict[str, Any]:
        """Handle a chain answer that is not a verified settle.

        Re-reads the escrow: if the refund landed anyway (ambiguous
        post-send failure, ``success`` absent), record the dedup row from
        the on-chain state. An admitted-but-unsealed leg (#4861 inflight)
        gets a bounded wait for the seal first — the settled answer is
        what the caller needs, and this call's POST is what settled, so it
        reports ``duplicate=False`` with the row's tx hash (#4856 ruling
        applied to the refund twin). Anything else returns a retryable
        failure — no dedup row, so the next request re-attempts the chain
        call (#2814).
        """
        logger.warning(
            "Escrow refund answer not a verified settle: client_id=%s job_id=%s response=%r",
            client_id,
            job_id,
            chain_response,
        )
        escrow_now = await self._fetch_escrow(client, job_id)
        if self._chain_refund_inflight(chain_response):
            escrow_now = await self._await_refund_settle(client, job_id, escrow_now)
        if self._escrow_refunded_on_chain(escrow_now):
            escrow_now = dict(escrow_now)
            if not escrow_now.get("refund_tx_hash") and isinstance(chain_response, dict):
                # The submitted leg's hash is the settling leg even when
                # the row has not caught up yet.
                escrow_now["refund_tx_hash"] = chain_response.get("refund_tx_hash") or chain_response.get("tx_hash")
            return await self._record_settled_refund(client_id, job_id, escrow_now, existing, duplicate=False)
        failure: dict[str, Any] = dict(chain_response) if isinstance(chain_response, dict) else {}
        failure["success"] = False
        failure["duplicate"] = False
        return failure

    def _cancel_live_job_for_refund(self, job_id: str) -> None:
        """#3067: terminal-transition a live job before the chain refund.

        The relay refunds escrows for expired QUEUED/RUNNING jobs; without the
        cancel a miner could still complete the job afterwards and the client
        would hold both the refund and the delivered work. Conditional UPDATE —
        the same discipline as ``PaymentService._cancel_live_job_for_refund``.
        A job that completed in the gap is refused exactly like the gate's
        COMPLETED check.
        """
        # Independent commit on its own connection: durable before the chain
        # POST, and decoupled from the request session's later commits.
        engine = cast(Engine, self.session.get_bind())
        with engine.begin() as conn:
            conn.execute(
                update(Job)
                .where(
                    col(Job.id) == job_id,
                    col(Job.state).in_((JobState.queued.value, JobState.running.value)),
                )
                .values(state=JobState.canceled.value)
            )
            state = conn.execute(select(col(Job.state)).where(col(Job.id) == job_id)).scalar_one_or_none()
        if state == JobState.completed.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"job_id={job_id} is COMPLETED; a completed job is released, not refunded",
            )

    def _mark_job_payment_refunded(self, job_id: str, refund_tx_hash: Any) -> None:
        """#3067: record the settled refund on the job's live payment row.

        The relay previously left ``JobPayment.status`` untouched, so the
        coordinator ledger kept claiming escrowed funds the chain had already
        returned. CAS from the refundable states — same guard as
        ``_mark_refunded``.
        """
        engine = cast(Engine, self.session.get_bind())
        with engine.begin() as conn:
            payment_id = conn.execute(
                select(col(JobPayment.id))
                .where(
                    col(JobPayment.job_id) == job_id,
                    col(JobPayment.status).in_(tuple(REFUNDABLE_STATES | {"refunded"})),
                )
                .order_by(col(JobPayment.created_at).desc(), col(JobPayment.id).desc())
                .limit(1)
            ).scalar_one_or_none()
            if payment_id is None:
                return
            now = datetime.now(UTC)
            conn.execute(
                update(JobPayment)
                .where(
                    col(JobPayment.id) == payment_id,
                    col(JobPayment.status).in_(tuple(REFUNDABLE_STATES | {"refunded"})),
                )
                .values(
                    status="refunded",
                    refunded_at=now,
                    updated_at=now,
                    refund_transaction_hash=refund_tx_hash,
                )
            )

    async def _finish_refund(
        self,
        client: AsyncAITBCHTTPClient,
        client_id: str,
        job_id: str,
        reason: str,
        chain_response: Any,
        existing: EscrowRefundRelay | None,
    ) -> dict[str, Any]:
        """Record the settled refund and shape the relay response.

        Only a verified settle (``success: true`` + refund_tx_hash) records
        the dedup row; anything else re-checks the escrow on-chain or
        returns a retryable failure (#2814).
        """
        if not self._chain_refund_settled(chain_response):
            return await self._ambiguous_refund_result(client, client_id, job_id, chain_response, existing)

        refund_tx_hash = chain_response["refund_tx_hash"]
        contract_id = chain_response.get("contract_id")
        await run_in_threadpool(self._mark_job_payment_refunded, job_id, refund_tx_hash)
        row = EscrowRefundRelay(client_id=client_id, job_id=job_id, tx_hash=refund_tx_hash, contract_id=contract_id)
        stored = await run_in_threadpool(self._insert_or_existing, row)
        if stored is not None:
            if stored.tx_hash:
                # Concurrent identical refund: the row landed first — the chain
                # call may or may not have sealed; return the stored result.
                return self._stored_result(stored)
            # A concurrent wedge row (no tx_hash) won the insert — heal it
            # with the verified hash.
            await run_in_threadpool(self._fill_dedup_row, stored, tx_hash=refund_tx_hash, contract_id=contract_id)
        # Audit: one line per relay — client, job, reason and the tx, never payload detail.
        logger.info(
            "Escrow refund relayed: client_id=%s job_id=%s contract_id=%s refund_tx_hash=%s reason=%s",
            client_id,
            job_id,
            contract_id,
            refund_tx_hash,
            reason,
        )
        result: dict[str, Any] = dict(chain_response)
        result["success"] = True
        result["contract_id"] = contract_id
        result["refund_tx_hash"] = refund_tx_hash
        result["duplicate"] = False
        return result
