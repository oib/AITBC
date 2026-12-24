"""Proposal execution/timelock methods for ``GovernanceService`` (#1860 Phase 6 split).

Pure-move split of the execution-side methods of
``governance_service.governance_service``: ``execute_proposal``,
``_submit_service_signed_execute``, ``_enforce_execution_timelock`` and
``_apply_parameter_change`` now live on the ``_ExecutionMixin`` base class.
``governance_service.py`` composes ``GovernanceService`` from this mixin
and the votes mixin, so the method surface — including
``GovernanceService.<method>`` attribute access used by tests — is
unchanged. Moved code is byte-identical; ``_OPS_ERRORS`` comes from
``governance_service_common``.

Import ``governance_service.governance_service`` (or
``governance_service.services``); this module is not meant to be imported
directly.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import update
from sqlmodel import col, select

from ..config import settings
from ..domain.governance import Proposal, ProposalExecutionLog, ProposalStatus
from .governance_service_common import _OPS_ERRORS

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..clients.blockchain import BlockchainClient

logger = logging.getLogger(__name__)


def _execute_chain_refusal(exc: httpx.HTTPStatusError, proposal_id: str) -> Exception:
    """Translate a chain-side 4xx on EXECUTE submit into a caller-visible refusal.

    Mempool admission refuses GOVERNANCE_EXECUTE txs for concrete reasons
    (executor allowlist, payload binding, already-executed proposal) — those
    used to surface as a generic 500, which the CLI reported as an opaque
    ambiguous request (#4767). 5xx and transport failures pass through
    unchanged so transient chain errors keep their retry semantics.
    """
    status = exc.response.status_code if exc.response is not None else 0
    if not 400 <= status < 500:
        return exc
    detail = ""
    body: Any = None
    try:
        body = exc.response.json() if exc.response is not None else None
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = str(body.get("detail") or body.get("error") or "")
    if not detail and exc.response is not None:
        detail = (exc.response.text or "")[:300]
    suffix = f": {detail}" if detail else ""
    return ValueError(f"chain refused GOVERNANCE_EXECUTE for {proposal_id} (HTTP {status}){suffix}")


class _ExecutionMixin:
    if TYPE_CHECKING:
        # Attributes and sibling methods supplied by ``GovernanceService``
        # (and the votes mixin) once the bases are composed — declared here
        # so mypy can check the moved bodies.
        session: AsyncSession
        _blockchain: BlockchainClient

        @staticmethod
        def _verify_client_signed_tx(
            signed_tx: dict[str, Any],
            tx_type: str,
            expected_signer: str,
            expected_payload_fields: dict[str, Any],
        ) -> None: ...

        async def get_proposal(self, proposal_id: str) -> Proposal | None: ...

        async def _stamp_executed_after_execute(
            self,
            proposal_id: str,
            proposal: Proposal,
            execution_log: ProposalExecutionLog,
            *,
            tx_hash: str | None,
            block_height: int | None,
            automation_result: dict[str, Any] | None,
        ) -> Proposal: ...

    # Proposal Execution Methods
    async def execute_proposal(
        self,
        proposal_id: str,
        executor_address: str = "",
        signed_tx: dict[str, Any] | None = None,
    ) -> Proposal | None:
        """Execute a passed proposal and log the steps.

        The execution timelock is always enforced first — see
        :meth:`_enforce_execution_timelock`. It is checked whether or not this
        deployment submits transactions on-chain, and a proposal whose timelock
        cannot be verified is refused rather than exempted.

        When on-chain submission is enabled, a GOVERNANCE_EXECUTE transaction is
        then submitted and its tx_hash stored on the proposal.

        Raises:
            ValueError: If the proposal has not succeeded, or its timelock cannot
                be verified or has not expired. The refusal is recorded in the
                proposal's execution log.
        """
        proposal = await self.get_proposal(proposal_id)
        if not proposal:
            return None

        if proposal.status != "succeeded":
            raise ValueError(f"Proposal not in succeeded state: {proposal.status}")

        # #2874: claim the execution atomically BEFORE any side effect. Two
        # concurrent racers both pass the status read above; without this
        # claim each submits its own GOVERNANCE_EXECUTE tx and applies the
        # parameter change before the once-only stamp notices. The
        # conditional UPDATE is the mutex — only one session flips
        # SUCCEEDED -> EXECUTING.
        claim = await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal_id,
                col(Proposal.status) == ProposalStatus.SUCCEEDED,
            )
            .values(status=ProposalStatus.EXECUTING, execution_claimed_at=datetime.now(UTC))
        )
        await self.session.commit()
        if getattr(claim, "rowcount", None) == 0:
            await self.session.refresh(proposal)
            raise ValueError(f"Proposal execution already in progress: {proposal.status}")
        proposal.status = ProposalStatus.EXECUTING

        # Log execution start
        execution_log = ProposalExecutionLog(proposal_id=proposal_id, execution_step="start", status="pending", result={})
        self.session.add(execution_log)

        try:
            # V23-18: enforce the timelock before anything is written, and independently of
            # whether this deployment submits transactions on-chain. This check used to live
            # inside the on-chain branch below, which meant the default configuration
            # (enable_onchain_submission=False) executed proposals with no timelock at all.
            await self._enforce_execution_timelock(proposal)

            # #3249: the parameter apply runs BEFORE the EXECUTE relay. The
            # old order relayed GOVERNANCE_EXECUTE first, so a failed apply
            # left a sealed on-chain EXECUTE that reconcile later stamped
            # EXECUTED — "executed" on chain and in the explorer while the
            # parameter never changed, with retry impossible (EXECUTED is
            # terminal). Applying first means the chain only ever sees an
            # EXECUTE for a change that actually landed; a failed apply
            # relays nothing and stays retryable in SUCCEEDED.
            automation_result = None
            if proposal.proposal_type == "parameter_change" and proposal.proposal_value:
                automation_result = await self._apply_parameter_change_converged(proposal_id, proposal, execution_log)

            tx_hash, block_height = await self._relay_execute_tx(proposal, proposal_id, executor_address, signed_tx)
            if tx_hash:
                # #5126: persist the relayed hash IMMEDIATELY — pre-fix the row
                # only learned it at stamp time, so a crash after the relay
                # left a stranded EXECUTING row with no way to probe the chain
                # precisely. With the hash on the row, recovery can tell a
                # still-pending EXECUTE (never rolled back) from an evicted or
                # never-sealed one (released for retry).
                await self.session.execute(
                    update(Proposal)
                    .where(
                        col(Proposal.proposal_id) == proposal_id,
                        col(Proposal.status) == ProposalStatus.EXECUTING,
                    )
                    .values(execution_tx_hash=tx_hash)
                )
                await self.session.commit()
                proposal.execution_tx_hash = tx_hash
            reverted, block_height = await self._confirm_execute_seal(
                proposal_id, proposal, execution_log, tx_hash, block_height, automation_result=automation_result
            )
            if reverted is not None:
                return reverted

            return await self._stamp_executed_after_execute(
                proposal_id,
                proposal,
                execution_log,
                tx_hash=tx_hash,
                block_height=block_height,
                automation_result=automation_result,
            )
        except Exception as e:
            # Log execution failure and release the #2874 claim so a later
            # retry can run — same retry semantics as before the claim
            # existed (a failed execute always left the proposal
            # succeeded). The conditional UPDATE only reverts a row still
            # in EXECUTING; a reconcile stamp that already moved it to
            # EXECUTED is left alone.
            execution_log.status = "failed"
            execution_log.error_message = str(e)
            await self.session.execute(
                update(Proposal)
                .where(
                    col(Proposal.proposal_id) == proposal_id,
                    col(Proposal.status) == ProposalStatus.EXECUTING,
                )
                .values(status=ProposalStatus.SUCCEEDED)
            )
            proposal.status = ProposalStatus.SUCCEEDED
            await self.session.commit()
            raise

    async def _relay_execute_tx(
        self,
        proposal: Proposal,
        proposal_id: str,
        executor_address: str,
        signed_tx: dict[str, Any] | None,
    ) -> tuple[str | None, int | None]:
        """Relay the GOVERNANCE_EXECUTE (client- or service-signed).

        Returns ``(tx_hash, block_height)`` — both ``None`` when on-chain
        submission is off. Chain-side 4xx refusals become caller-visible
        :class:`ValueError`s via :func:`_execute_chain_refusal`.
        """
        if settings.enable_onchain_submission and signed_tx is not None:
            self._verify_client_signed_tx(
                signed_tx,
                "GOVERNANCE_EXECUTE",
                executor_address,
                {"proposal_id": proposal_id, "executor": executor_address, "chain_id": proposal.chain_id},
            )
            # #5155: a wallet-signed EXECUTE gets the same consistency refusals
            # the service-signed path carries — the field check above never
            # looked at the payload bytes, so a stranger-substituted or
            # post-voting-amended payload relayed freely. Plus the
            # client-specific fact: the signed bytes must equal what voters
            # approved — v13 would reject a divergence at apply, and an honest
            # relay refuses rather than relaying it.
            await self._verify_sealed_execute_consistency(proposal, proposal_id)
            # #5194: an empty record is not a match — the guard this replace
            # keyed on ``if record_payload`` let an empty-record proposal skip
            # the comparison entirely, so empty-record + stranger-payload
            # relayed freely. Empty + empty is the only empty case that passes.
            signed_payload = (signed_tx.get("payload") or {}).get("execution_payload")
            # #5240: raw equality refused every legitimate row whose sealed
            # truth is the resolved shape — the either-match binds exactly
            # the record-derived shapes and nothing else.
            if not _execution_payload_matches_record(proposal, signed_payload):
                raise ValueError(
                    f"Refusing to relay EXECUTE for proposal {proposal_id}: the signed execution_payload "
                    "diverges from the payload voters approved — either a re-proposal attack or a "
                    "post-voting amendment. Both require human review; a legitimate amendment deserves a fresh vote."
                )
            try:
                result = await self._blockchain.submit_signed_governance_tx(signed_tx)
            except httpx.HTTPStatusError as e:
                raise _execute_chain_refusal(e, proposal_id) from e
            return result.get("tx_hash") or result.get("transaction_hash"), result.get("block_height")
        if settings.enable_onchain_submission and settings.proposer_private_key:
            try:
                return await self._submit_service_signed_execute(proposal, proposal_id, executor_address)
            except httpx.HTTPStatusError as e:
                raise _execute_chain_refusal(e, proposal_id) from e
        return None, None

    async def _confirm_execute_seal(
        self,
        proposal_id: str,
        proposal: Proposal,
        execution_log: ProposalExecutionLog,
        tx_hash: str | None,
        block_height: int | None,
        *,
        automation_result: dict[str, Any] | None = None,
    ) -> tuple[Proposal | None, int | None]:
        """Wait for the chain verdict on the EXECUTE tx (#4767).

        Mempool admission is not execution — the previous code stamped
        EXECUTED on admission alone, so a tx the chain later rejected still
        read as executed everywhere. Returns ``(reverted_proposal, None)``
        when the wait expires unconfirmed (the caller returns it directly),
        else ``(None, block_height)`` with the seal height when known.
        """
        if not (tx_hash and settings.execute_confirm_timeout_seconds > 0):
            return None, block_height
        sealed = await self._await_execute_seal(tx_hash, proposal.chain_id, proposal_id)
        if sealed is None:
            reverted = await self._revert_unconfirmed_execute(
                proposal_id, proposal, execution_log, tx_hash=tx_hash, automation_result=automation_result
            )
            return reverted, None
        # #5252: sealed is not executed. The handler can decline the execution
        # at apply while the validly-formed tx seals — and pre-fix this path
        # stamped EXECUTED on the seal alone, so a refused execution read as
        # executed everywhere, terminally. The chain's answer is now
        # apply-truth: probe it before the stamp. A truthful non-execution is
        # the chain's verdict — raise like the rejected shape so the claim
        # reverts and a retry stays possible (chain-side v48 makes the retry
        # able to actually apply). An unreadable probe is unknown, never
        # success: take the unconfirmed-revert path — a genuinely executed
        # proposal is picked up by the reconcile probe on a later read, which
        # is exactly what that path is for.
        try:
            sealed_view = await self._blockchain.get_sealed_governance_proposal(proposal_id, proposal.chain_id)
        except _OPS_ERRORS:
            sealed_view = None
            probe_failed = True
        else:
            probe_failed = False
        if probe_failed:
            reverted = await self._revert_unconfirmed_execute(
                proposal_id, proposal, execution_log, tx_hash=tx_hash, automation_result=automation_result
            )
            return reverted, None
        if not (sealed_view or {}).get("executed"):
            raise ValueError(
                f"GOVERNANCE_EXECUTE tx {tx_hash} sealed but the chain declined the execution at apply "
                f"for proposal {proposal_id} — nothing executed; the claim reverts and a retry re-sends"
            )
        sealed_height = sealed.get("block_height")
        if isinstance(sealed_height, int) and not isinstance(sealed_height, bool):
            block_height = sealed_height
        return None, block_height

    async def _await_execute_seal(self, tx_hash: str, chain_id: str, proposal_id: str) -> dict[str, Any] | None:
        """Poll ``/rpc/transaction/{hash}`` until the EXECUTE seals or dies.

        Returns the confirmed transaction record (with ``block_height``),
        raises :class:`ValueError` when the chain reports the tx rejected —
        the outer handler logs the refusal and reverts the claim — and
        returns ``None`` when the wait expires with the tx still pending or
        invisible. Probe failures are "unknown", never "dead": they just
        consume the remaining wait.
        """
        deadline = time.monotonic() + settings.execute_confirm_timeout_seconds
        while True:
            tx = await self._transaction_probe(tx_hash, chain_id)
            if tx is not None:
                status = str(tx.get("status") or "").lower()
                if status == "rejected":
                    reason = tx.get("rejected_reason") or "no reason recorded"
                    raise ValueError(f"GOVERNANCE_EXECUTE tx {tx_hash} rejected by chain for proposal {proposal_id}: {reason}")
                height = tx.get("block_height")
                if status == "confirmed" or (isinstance(height, int) and not isinstance(height, bool)):
                    return tx
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(max(settings.execute_confirm_poll_seconds, 0.1))

    async def _transaction_probe(self, tx_hash: str, chain_id: str) -> dict[str, Any] | None:
        """Best-effort tx lookup — an unreadable chain is unknown, not absent."""
        try:
            return await self._blockchain.get_transaction(tx_hash, chain_id)
        except _OPS_ERRORS:
            return None

    async def _revert_unconfirmed_execute(
        self,
        proposal_id: str,
        proposal: Proposal,
        execution_log: ProposalExecutionLog,
        *,
        tx_hash: str,
        automation_result: dict[str, Any] | None = None,
    ) -> Proposal:
        """Release the EXECUTING claim when the EXECUTE tx never confirmed.

        The tx stays in the mempool — it may still seal, in which case the
        reconcile probe stamps EXECUTED on a later read. Recording the hash
        on the reverted SUCCEEDED row keeps the in-flight execute visible
        without claiming a result the chain has not produced (#4767).
        #5121: the parameter apply evidence rides along exactly as on the
        success path — the apply already ran before the relay (#3249), and
        without it in the log the reconcile's stamp gate
        (_has_successful_parameter_apply) can never verify the late seal,
        stranding the row 'succeeded' forever with the change applied and
        the EXECUTE on chain.
        """
        await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal_id,
                col(Proposal.status) == ProposalStatus.EXECUTING,
            )
            .values(status=ProposalStatus.SUCCEEDED, execution_tx_hash=tx_hash)
        )
        proposal.status = ProposalStatus.SUCCEEDED
        proposal.execution_tx_hash = tx_hash
        execution_log.status = "submitted"
        execution_log.result = {
            "tx_hash": tx_hash,
            "confirmed": False,
            "parameter_automation": automation_result,
            "note": (
                "EXECUTE admitted to mempool but not sealed within "
                "execute_confirm_timeout_seconds; reconcile stamps EXECUTED if it lands"
            ),
        }
        await self.session.commit()
        await self.session.refresh(proposal)
        return proposal

    async def _verify_sealed_execute_consistency(self, proposal: Proposal, proposal_id: str) -> dict[str, Any]:
        """The sealed-payload consistency facts every EXECUTE path refuses on (#5118, #5155).

        Shared by the service-signed and the client-signed relay paths
        deliberately — the audit series keeps finding drift between copied
        checks. Returns the verified sealed payload. Refuses when:
        the sealed payload cannot be verified (the chain would reject anyway);
        the sender lineage diverges (the newest-sealed payload is not the
        original proposer's); or the sealed payload diverges from the
        recorded — voted-on — payload (stranger substitution or post-voting
        amendment; both need human review, a legitimate amendment deserves a
        fresh vote). Lineage fields absent (pre-#5118 node) fail open — the
        consensus gate is the real refusal there, this layer is defence in
        depth. An empty record is not a match (#5194): a record carrying no
        reference means nothing was voted on, so a non-empty sealed payload
        diverges by definition — only empty + empty passes.
        """
        sealed = await self._blockchain.get_sealed_governance_proposal(proposal_id, proposal.chain_id)
        sealed_payload = (sealed or {}).get("execution_payload")
        if not isinstance(sealed_payload, dict):
            raise ValueError(
                f"Cannot verify sealed execution_payload for proposal {proposal_id} on "
                f"{proposal.chain_id} — refusing to submit an EXECUTE the v13 binding rejects"
            )
        consistent = (sealed or {}).get("reproposal_sender_consistent")
        if consistent is False:
            raise ValueError(
                f"Refusing to sign EXECUTE for proposal {proposal_id}: the sealed propose chain carries "
                "a re-proposal from a different sender than the original — the newest payload is not the "
                "original proposer's (AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1). Investigate before executing manually."
            )
        # #5240: either-match — see _execution_payload_matches_record.
        if not _execution_payload_matches_record(proposal, sealed_payload):
            raise ValueError(
                f"Refusing to sign EXECUTE for proposal {proposal_id}: the sealed execution_payload diverges "
                "from the payload voters approved — either a re-proposal attack or a post-voting amendment. "
                "Both require human review; a legitimate amendment deserves a fresh vote."
            )
        return sealed_payload

    async def _submit_service_signed_execute(
        self, proposal: Proposal, proposal_id: str, executor_address: str
    ) -> tuple[str | None, int | None]:
        """Submit a service-signed GOVERNANCE_EXECUTE for ``proposal_id``.

        v13: the tx payload must carry the ``execution_payload`` sealed at
        PROPOSE — without it the node rejects the tx (#1214). Refuses locally
        when the sealed payload cannot be verified rather than relaying a tx
        the chain is guaranteed to reject.
        """
        from aitbc.governance.onchain import build_execute_tx

        payload = build_execute_tx(proposal_id, executor_address, proposal.chain_id)
        # #5118: never sign a stranger-substituted or post-voting-amended
        # payload — the shared consistency facts live in
        # ``_verify_sealed_execute_consistency`` so the client-signed relay
        # path (#5155) cannot drift from them.
        payload["execution_payload"] = await self._verify_sealed_execute_consistency(proposal, proposal_id)
        result = await self._blockchain.submit_governance_tx(
            tx_type="GOVERNANCE_EXECUTE",
            sender=executor_address,
            private_key=settings.proposer_private_key,
            payload=payload,
            chain_id=proposal.chain_id,
        )
        return result.get("tx_hash") or result.get("transaction_hash"), result.get("block_height")

    async def _record_voting_end_height(self, proposal: Proposal, height: int) -> None:
        """First-writer-wins stamp of the real voting-end height (#5122).

        The conditional UPDATE is the race guard: a concurrent pass stamping the
        same row writes nothing here, and the earlier — more conservative —
        anchor stands. Committed at once so a refusal raised right after still
        leaves the anchor behind. A database failure propagates — a write that
        cannot be proven must fail the execution pass, not silently skip.
        """
        await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal.proposal_id,
                col(Proposal.voting_ended_height).is_(None),
            )
            .values(voting_ended_height=height)
        )
        await self.session.commit()
        proposal.voting_ended_height = height

    async def _voting_end_anchor(self, proposal: Proposal, current_height: int) -> int:
        """The chain height at which voting really ended, stamping on first use (#5122).

        Every write happens only when wall-clock ``voting_ends`` has passed, so
        the anchor can never precede the true end — observation lag only ever
        pushes it later, the safe direction.
        """
        anchor = proposal.voting_ended_height
        if anchor is not None:
            return anchor
        # voting_ends is non-nullable on the model — no None guard here.
        voting_ends = proposal.voting_ends
        if voting_ends.tzinfo is None:
            voting_ends = voting_ends.replace(tzinfo=UTC)
        if datetime.now(UTC) < voting_ends:
            raise ValueError(
                f"Cannot verify timelock for proposal {proposal.proposal_id}: voting has not ended yet "
                f"(ends {voting_ends.isoformat()}) — the timelock has not started"
            )
        await self._record_voting_end_height(proposal, current_height)
        return current_height

    async def _enforce_execution_timelock(self, proposal: Proposal) -> None:
        """Refuse execution unless the timelock is provably expired (V23-18).

        A timelock is a safety control, so every path that cannot *prove* the delay
        elapsed refuses rather than proceeds. Three things can go missing, and each is
        a refusal:

        - the proposal has no recorded on-chain block height (its GOVERNANCE_PROPOSE
          submission failed, or it predates on-chain governance);
        - it has no recorded ``voting_ends_block``;
        - the chain is unreachable, so there is no current height to compare against.

        The previous implementation treated the first of these as "no timelock applies"
        and executed, which turned a best-effort on-chain submission into a silent
        load-bearing part of a safety control: one RPC hiccup at creation time produced a
        proposal that later executed instantly.

        Raises:
            ValueError: If the timelock cannot be verified, or has not expired.
        """
        import logging

        logger = logging.getLogger(__name__)

        if not settings.require_execution_timelock:
            logger.warning(
                "Execution timelock BYPASSED for proposal %s: require_execution_timelock is False. "
                "This is a development-only setting.",
                proposal.proposal_id,
            )
            return

        if proposal.block_height is None:
            raise ValueError(
                f"Cannot verify timelock for proposal {proposal.proposal_id}: no on-chain block "
                "height was recorded at creation, so there is no point to measure the delay from. "
                "The GOVERNANCE_PROPOSE submission likely failed; re-submit the proposal."
            )

        is_emergency = proposal.proposal_type == "emergency"

        # Proposals created before V23-18 have no voting_ends_block. Refuse rather than
        # reconstruct one: deriving it from current settings would produce whatever answer
        # the current configuration implies, which is not evidence of anything.
        if proposal.voting_ends_block is None:
            raise ValueError(
                f"Cannot verify timelock for proposal {proposal.proposal_id}: no voting_ends_block "
                "was recorded at creation. Proposals created before this field existed must be "
                "re-submitted to be executed on-chain."
            )

        try:
            current_height = await self._blockchain.get_block_height(proposal.chain_id)
        except Exception as e:
            # Unreachable chain means unknown height. Unknown height means the delay is
            # unproven, and unproven means refused — an unreachable chain must not become
            # a way to execute a proposal early.
            raise ValueError(
                f"Cannot verify timelock for proposal {proposal.proposal_id}: chain {proposal.chain_id} is unreachable ({e})"
            ) from e

        # #5122: the timelock counts from the chain height at which voting REALLY
        # ended — the first height observed at-or-after the wall-clock
        # ``voting_ends`` — never from ``voting_ends_block``. The planned block
        # assumes the configured cadence; when the fleet beats it (bc-2: 81 s
        # configured, ~68.5 s real) the chain is far past the planned height when
        # voting actually ends, and counting from it means the timelock is partly
        # or wholly spent at the moment it was meant to start. The helper
        # self-heals the anchor at first observation past the end.
        anchor = await self._voting_end_anchor(proposal, current_height)

        effective_timelock = settings.emergency_timelock_blocks if is_emergency else settings.timelock_blocks
        blocks_since_voting_ended = current_height - anchor

        if blocks_since_voting_ended < effective_timelock:
            raise ValueError(
                f"Timelock not expired: {blocks_since_voting_ended} blocks since voting ended, "
                f"need {effective_timelock}"
                f"{' (emergency fast-track)' if is_emergency else ''}"
            )

    async def _prior_successful_automation(self, proposal_id: str) -> dict[str, Any] | None:
        """The automation result a prior execution attempt recorded as applied.

        #5120: the scan deliberately covers rows whose relay FAILED — the
        apply evidence lives on the attempt row independent of how the rest
        of that attempt ended, and it is the only proof the setting changed.
        """
        logs = await self.session.execute(select(ProposalExecutionLog).where(ProposalExecutionLog.proposal_id == proposal_id))
        for log in logs.scalars():
            automation = (log.result or {}).get("parameter_automation")
            if isinstance(automation, dict) and automation.get("applied"):
                return automation
        return None

    async def _apply_parameter_change_converged(
        self, proposal_id: str, proposal: Proposal, execution_log: ProposalExecutionLog
    ) -> dict[str, Any]:
        """Apply the parameter change with convergence semantics (#5120).

        #3249 orders the apply before the relay so the chain never seals an
        EXECUTE for a change that failed — but the mirror-image failure is a
        chain refusal AFTER a successful apply: the setting is changed while
        the record says nothing, and because the market/pool-hub endpoints
        refuse a repeat apply with 409 (``old_value`` no longer matches once
        the value has moved), every retry re-failed the apply and the proposal
        deadlocked in SUCCEEDED. Two rules repair it without touching the
        #3249 ordering:

        - the apply result is written into this attempt's execution-log row
          and committed BEFORE the relay runs, so a later refusal still
          leaves the honest record that the setting was changed;
        - a prior attempt's applied record proves the change already
          converged, so the retry skips the re-apply and goes straight at
          the relay — no 409 deadlock, no double application.
        """
        prior = await self._prior_successful_automation(proposal_id)
        if prior is not None:
            skipped = dict(prior)
            skipped["retry_skipped_reapply"] = True
            return skipped
        result = await self._apply_parameter_change(proposal)
        if not result.get("applied"):
            raise ValueError(f"parameter apply failed: {result}")
        execution_log.result = {**(execution_log.result or {}), "parameter_automation": result}
        await self.session.commit()
        return result

    async def _apply_parameter_change(self, proposal: Proposal) -> dict[str, Any]:
        """Apply a governance-approved parameter change to the target service (v0.10.1).

        Calls the target service's parameter API (POST /v1/{service}/parameters/apply)
        with the parameter change details from the proposal's ``proposal_value``.
        """
        import httpx

        params = proposal.proposal_value
        target_service = params.get("target_service", "")
        parameter_name = params.get("parameter_name", "")
        new_value = params.get("new_value")

        if not target_service or not parameter_name:
            return {"applied": False, "reason": "missing target_service or parameter_name"}

        # Map target_service to its parameter-apply endpoint. The routes are not
        # uniform: pool-hub mounts its router at /v1/parameters while market
        # serves /v1/market/parameters/apply directly on the app.
        service_endpoints = {
            "poolhub": f"{settings.poolhub_url}/v1/parameters/apply",
            "market": f"{settings.market_url}/v1/market/parameters/apply",
        }

        if target_service == "blockchain":
            # Direct config change not supported via API — log warning
            return {"applied": False, "reason": "blockchain parameter changes require manual config update"}

        endpoint = service_endpoints.get(target_service)
        if not endpoint:
            return {"applied": False, "reason": f"unknown target_service: {target_service}"}
        payload = {
            "proposal_id": proposal.proposal_id,
            "target_service": target_service,
            "parameter_name": parameter_name,
            "old_value": params.get("old_value"),
            "new_value": new_value,
            "description": params.get("description", ""),
        }

        headers = {}
        if target_service == "market":
            # #2605: parameters/apply is operator-tier on market — prefer the
            # operator credential, fall back to the user key for deployments
            # that have not split tiers yet.
            market_key = settings.market_operator_api_key or settings.market_api_key
            if market_key:
                headers["X-Api-Key"] = market_key
        if target_service == "poolhub" and settings.poolhub_api_key:
            # pool-hub authenticates this call on X-PoolHub-Key
            # (apps/pool-hub .../routers/parameters.py), not X-Api-Key.
            headers["X-PoolHub-Key"] = settings.poolhub_api_key

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
                if resp.status_code == 200:
                    result = resp.json()
                    return {"applied": True, "target_service": target_service, "result": result}
                else:
                    return {
                        "applied": False,
                        "target_service": target_service,
                        "status_code": resp.status_code,
                        "error": resp.text,
                    }
        except _OPS_ERRORS as e:
            return {"applied": False, "target_service": target_service, "error": str(e)}


def _execution_payload_matches_record(proposal: Any, candidate_payload: Any) -> bool:
    """#5240: the composed #5194 x #5125 comparison — does a sealed or signed
    execution_payload match what voters approved?

    The record stores the canonicalized shape post-#5120, but the chain seals
    ``resolve_execution_payload`` of the record — and rows created without an
    explicit ``proposal_type`` never canonicalize (the canonicalization keys
    on the caller-supplied type while resolution stamps the effective type),
    so their raw record and their sealed truth LEGITIMATELY diverge in shape.
    Pre-#5120 legacy rows can carry either seal shape for the same reason in
    reverse. Either match binds — both shapes derive strictly from the
    record's own fields, exactly as #5158 specified for the height read-back;
    a stranger's content matches neither, so the fail-closed protection is
    undiminished.
    """
    if not isinstance(candidate_payload, dict):
        return False
    # Rows created without an explicit payload store NULL (the
    # canonicalization keys on the caller-supplied type) — NULL and ``{}``
    # are the same empty record, per #5194's own empty+empty contract.
    record = getattr(proposal, "execution_payload", None) or {}
    if isinstance(record, dict) and candidate_payload == record:
        return True
    from aitbc.governance.onchain import resolve_execution_payload

    resolved = resolve_execution_payload(
        getattr(proposal, "proposal_type", "general") or "general",
        record,
        getattr(proposal, "proposal_value", None),
    )
    return candidate_payload == resolved


def _canonicalize_execution_payload(proposal_data: dict[str, Any]) -> Any:
    """#5120: resolve the execution_payload into the chain-contract shape at
    record time — the record then carries exactly what the PROPOSE seals, so
    #5118's voted-payload equality check at execute time sees record == sealed
    by construction. Idempotent: an explicit chain-shape payload passes through.
    """
    if not proposal_data.get("proposal_type"):
        return proposal_data.get("execution_payload")
    from aitbc.governance.onchain import resolve_execution_payload

    return resolve_execution_payload(
        proposal_data["proposal_type"],
        proposal_data.get("execution_payload"),
        proposal_data.get("proposal_value"),
    )


def _assert_payload_field_matches(key: str, actual: Any, expected: Any) -> None:
    """One field of the signed-payload binding (#5119 extracted for c901).

    Numerics compare as decimals; dict values (parameters,
    execution_payload) compare by content — str() would make key order
    significant and case-folding would corrupt nested values; everything
    else compares case-folded string form.
    """
    if isinstance(expected, (int, float, Decimal)) and isinstance(actual, (int, float, Decimal)):
        if Decimal(str(actual)) != Decimal(str(expected)):
            raise ValueError(f"signed_tx.payload.{key} does not match the request")
    elif isinstance(expected, dict):
        if not isinstance(actual, dict) or actual != expected:
            raise ValueError(f"signed_tx.payload.{key} does not match the request")
    elif str(actual or "").lower() != str(expected).lower():
        raise ValueError(f"signed_tx.payload.{key} does not match the request")


def _payload_field_matches(actual: Any, expected: Any) -> bool:
    """Boolean twin of ``_assert_payload_field_matches`` — same comparison
    rules (numerics as decimals, dicts by content, everything else
    case-folded string form), True/False instead of raising. Used where a
    mismatch is a verdict, not caller error (#5158)."""
    if isinstance(expected, (int, float, Decimal)) and isinstance(actual, (int, float, Decimal)):
        return Decimal(str(actual)) == Decimal(str(expected))
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual == expected
    return str(actual or "").lower() == str(expected).lower()
