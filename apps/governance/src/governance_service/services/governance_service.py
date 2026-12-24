"""
Governance service for managing governance operations
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
from typing import Any, cast

from sqlalchemy import func, inspect as sa_inspect, or_, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import col, select

from aitbc.utils.units import units_to_ait

from ..clients.blockchain import BlockchainClient
from ..config import settings
from ..domain.governance import (
    DaoTreasury,
    Delegation,
    GovernanceProfile,
    GovernanceToken,
    Proposal,
    ProposalExecutionLog,
    ProposalStatus,
    TokenStake,
    Vote,
    VoteType,
)

# re-exported; lives in governance_service_common now
from .governance_service_common import (
    _OPS_ERRORS,
    _RECONCILE_FAIL_CACHE_SECONDS,
    _RECONCILE_NEG_CACHE_SECONDS,
    _RECONCILE_PROBE_CONCURRENCY,
    _RECONCILE_PROBE_MAX_PER_CALL,
    _VOTE_UNIQUE_INDEX,  # noqa: F401
    _parse_datetime,
)
from .governance_service_execution import _ExecutionMixin
from .governance_service_votes import _VotesMixin


def _voting_window(blocks: int) -> timedelta:
    """#3248: wall-clock voting window for a block count.

    Converts at the configured fleet cadence (``block_time_seconds``) —
    the old hardcoded 2 s assumed a cadence bc-2 does not have, so the
    service-derived ``voting_ends`` closed votes ~40× earlier than the
    sealed ``voting_ends_block`` window the CLI signs.
    """
    return timedelta(seconds=blocks * settings.block_time_seconds)


def _usable_circulating_ait(supply: Any) -> Decimal | None:
    """#4387: the circulating figure from a supply reply, or None when the
    reply cannot prove a positive amount — missing key, null, zero,
    negative, non-numeric, non-finite, or a non-dict body. Callers treat
    None as 'unreadable' (unreachable quorum / no early close), never as 0.
    """
    if not isinstance(supply, dict):
        return None
    raw = supply.get("circulating_ait")
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


logger = logging.getLogger(__name__)

# Caller-settable fields on POST /v1/governance/proposals (and the transaction
# relay, which forwards the same body). Everything else — status, vote
# tallies, quorum/threshold, on-chain anchors, execution markers — is
# server-controlled: the request signature proves key ownership, not field
# sanity, so Proposal(**data) must never see them (#2872).
_PROPOSAL_CALLER_FIELDS = frozenset(
    {
        "proposal_id",
        "proposer_id",
        "title",
        "description",
        "category",
        "proposal_type",
        "proposal_value",
        "proposal_metadata",
        "execution_payload",
        "chain_id",
        "voting_starts",
        "voting_ends",
    }
)

# Caller-settable fields on POST /v1/governance/profiles (#2876).
_PROFILE_CALLER_FIELDS = frozenset({"user_id"})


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


class GovernanceService(_VotesMixin, _ExecutionMixin):
    def __init__(self, session: AsyncSession, blockchain_client: BlockchainClient | None = None):
        self.session = session
        self._blockchain = blockchain_client or BlockchainClient(
            rpc_url=settings.blockchain_rpc_url,
        )

    @staticmethod
    def _verify_client_signed_tx(
        signed_tx: dict[str, Any],
        tx_type: str,
        expected_signer: str,
        expected_payload_fields: dict[str, Any],
    ) -> None:
        """Reject a client-signed governance tx that does not match the action.

        Checks the self-consistency the record layer relies on: the tx type,
        that ``from``/``to`` equal the claimed acting address (signature
        recovery itself happens in ``submit_signed_governance_tx``), and that
        the payload fields the node validates name this specific action —
        otherwise a signature made for a different proposal/vote could be
        re-attached to this request.

        Raises ValueError on any mismatch.
        """
        if not isinstance(signed_tx, dict):
            raise ValueError("signed_tx must be an object")
        if signed_tx.get("type") != tx_type:
            raise ValueError(f"signed_tx.type must be {tx_type}")
        for field in ("from", "to"):
            if str(signed_tx.get(field, "")).lower() != expected_signer.lower():
                raise ValueError(f"signed_tx.{field} must equal the acting address")
        payload = signed_tx.get("payload") or {}
        for key, expected in expected_payload_fields.items():
            _assert_payload_field_matches(key, payload.get(key), expected)

    async def list_profiles(
        self,
        role: str | None = None,
        user_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[GovernanceProfile]:
        """List governance profiles.

        ``limit`` is opt-in: internal callers (e.g. dedup scans) must not
        silently truncate, so ``None`` keeps the unbounded read.
        """
        stmt = select(GovernanceProfile)
        if role:
            stmt = stmt.where(GovernanceProfile.role == role)
        if user_id:
            stmt = stmt.where(GovernanceProfile.user_id == user_id)
        if offset:
            stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_profile(self, profile_id: str) -> GovernanceProfile | None:
        """Get a specific governance profile"""
        stmt = select(GovernanceProfile).where(GovernanceProfile.profile_id == profile_id)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def create_profile(self, profile_data: dict[str, Any]) -> GovernanceProfile:
        """Create a new governance profile.

        #2876: caller-settable fields only — ``user_id`` (the route binds it
        to the signing address). ``role``, power counters, ``delegate_to``,
        ``profile_id`` and timestamps are server-controlled: the signature
        proves key ownership, not field sanity, so ``GovernanceProfile(**data)``
        must never see them (self-asserted admin role / squatted PK).
        """
        dropped = sorted(set(profile_data) - _PROFILE_CALLER_FIELDS)
        if dropped:
            logger.info("create_profile ignoring non-caller fields: %s", ", ".join(dropped))
        fields = {k: v for k, v in profile_data.items() if k in _PROFILE_CALLER_FIELDS}
        # #3251: profile_id IS the user key — _ensure_governance_profile and
        # the proposer_id/voter_id FKs all key on the actor address. A
        # generated gov_* id here meant the next propose/vote missed the
        # profile lookup and hit the user_id unique constraint (500).
        profile = GovernanceProfile(profile_id=fields["user_id"], **fields)
        self.session.add(profile)
        await self.session.commit()
        await self.session.refresh(profile)
        return profile

    async def list_proposals(
        self,
        status: str | None = None,
        category: str | None = None,
        proposer_id: str | None = None,
        limit: int = 100,
        include_payload: bool = True,
    ) -> list[Proposal]:
        """List governance proposals.

        ``limit`` bounds the SQL read *before* the on-chain reconcile probes —
        one GET used to scan every proposal and fire an RPC probe per row
        (#1406). ``include_payload=False`` defers the three JSON payload
        columns (``proposal_value``/``proposal_metadata``/
        ``execution_payload``) — the list route serves summaries and must
        not materialize them (#3894). Callers that need the payloads keep
        the default.
        """
        stmt = select(Proposal)
        if not include_payload:
            stmt = stmt.options(
                # cast: mypy sees the Field type (dict), not the mapped
                # attribute defer() expects.
                defer(cast(Any, Proposal.proposal_value)),
                defer(cast(Any, Proposal.proposal_metadata)),
                defer(cast(Any, Proposal.execution_payload)),
            )
        if status:
            stmt = stmt.where(Proposal.status == status)
        if category:
            stmt = stmt.where(Proposal.category == category)
        if proposer_id:
            stmt = stmt.where(Proposal.proposer_id == proposer_id)
        result = await self.session.execute(stmt.limit(limit))
        proposals = list(result.scalars().all())
        # Probes are one RPC call per proposal: run them bounded-concurrent
        # (a list over N stale proposals used to serialize N RPCs), then
        # stamp serially — AsyncSession is not safe for concurrent writes.
        # #3894: also cap the probe count per call — an unauthenticated
        # list of 500 rows must not fan out 500 RPCs even concurrently.
        semaphore = asyncio.Semaphore(_RECONCILE_PROBE_CONCURRENCY)
        probe_slice = proposals[:_RECONCILE_PROBE_MAX_PER_CALL]

        async def _probe(p: Proposal) -> dict[str, Any] | None:
            async with semaphore:
                return await self._reconcile_probe_onchain(p)

        sealed_answers = await asyncio.gather(*(_probe(p) for p in probe_slice))
        for proposal, sealed in zip(probe_slice, sealed_answers, strict=True):
            if sealed and sealed.get("executed"):
                await self._stamp_executed_from_chain(proposal, sealed)
        return proposals

    async def get_proposal(self, proposal_id: str) -> Proposal | None:
        """Get a specific proposal"""
        stmt = select(Proposal).where(Proposal.proposal_id == proposal_id)
        result = await self.session.execute(stmt)
        proposal = result.scalars().first()
        if proposal is not None:
            await self._reconcile_missing_height_onchain(proposal)
            await self._reconcile_executed_onchain(proposal)
        return proposal

    def _sealed_propose_matches_record(self, proposal: Proposal, sealed: dict[str, Any]) -> bool:
        """#5158: the height read-back accepts a sealed PROPOSE only when it
        is the record's own — sender AND voter-visible payload both match.

        The proposal_id is public the moment the record exists, so nothing
        stops anyone from sealing their own GOVERNANCE_PROPOSE under it with
        any content they like. An unchecked read-back would anchor the
        record to the stranger's transaction: height, voting window, and —
        through the v13/v42 binding — executable content become the
        stranger's while the service treats the record as its own. The
        sender check alone is not sufficient either: in the client-signed
        flow the proposer key is the client's own, so the record's proposer
        may be the attacker. Both halves bind; a mismatch refuses the
        adoption, leaves the record heightless, and logs both senders.
        """
        proposer = (proposal.proposer_id or "").lower()
        sealed_sender = (sealed.get("original_sender") or sealed.get("sender") or "").lower()
        if not proposer or not sealed_sender or sealed_sender != proposer:
            logger.warning(
                "height read-back refused for %s: sealed PROPOSE sender %r is not the record proposer %r",
                proposal.proposal_id,
                sealed.get("original_sender") or sealed.get("sender"),
                proposal.proposer_id,
            )
            return False
        payload = sealed.get("payload") or {}
        checks = (
            ("title", payload.get("title"), proposal.title),
            ("description", payload.get("description"), proposal.description),
            ("proposal_type", payload.get("proposal_type"), proposal.proposal_type),
            ("parameters", payload.get("parameters"), proposal.proposal_value),
        )
        mismatched = [key for key, actual, expected in checks if not _payload_field_matches(actual, expected)]
        if mismatched:
            logger.warning(
                "height read-back refused for %s: sealed payload fields %s do not match the record "
                "(sealed sender %r, record proposer %r)",
                proposal.proposal_id,
                mismatched,
                sealed.get("original_sender") or sealed.get("sender"),
                proposal.proposer_id,
            )
            return False
        return self._sealed_execution_payload_matches(proposal, sealed, payload)

    @staticmethod
    def _sealed_execution_payload_matches(proposal: Proposal, sealed: dict[str, Any], payload: dict[str, Any]) -> bool:
        """The execution_payload half of the #5158 binding. The record stores
        the canonicalized shape (#5120), so resolution is idempotent for it —
        but records predating the canonicalization may carry the raw shape.
        Either match binds, because both derive strictly from the record's own
        fields; a stranger's content matches neither."""
        from aitbc.governance.onchain import resolve_execution_payload

        sealed_ep = payload.get("execution_payload", sealed.get("execution_payload"))
        candidates = [
            proposal.execution_payload,
            resolve_execution_payload(proposal.proposal_type, proposal.execution_payload, proposal.proposal_value),
        ]
        if any(isinstance(sealed_ep, dict) and sealed_ep == c for c in candidates if isinstance(c, dict)):
            return True
        logger.warning(
            "height read-back refused for %s: sealed execution_payload does not match the record "
            "(sealed sender %r, record proposer %r)",
            proposal.proposal_id,
            sealed.get("original_sender") or sealed.get("sender"),
            proposal.proposer_id,
        )
        return False

    async def _reconcile_missing_height_onchain(self, proposal: Proposal) -> None:
        """Read a lost PROPOSE answer back from the chain (#5127).

        A submit that times out counts as failed although the PROPOSE may
        still seal — the record then has no block height and the timelock
        refuses execution for good. When a heightless record is read, probe
        the canonical sealed-proposal view once: if the PROPOSE did seal,
        backfill tx_hash/block_height/voting_ends_block and the proposal
        lives normally. A genuine never-sealed submission probes empty and
        stays heightless — that refusal is deliberate. Failure-soft like
        the execute reconcile: a sick node must not break a read, and the
        negative/failure caches (shared with the execute probe — same
        endpoint, same key) keep a sick node from being hammered.
        """
        if proposal.block_height is not None:
            return
        key = (proposal.chain_id, proposal.proposal_id)
        if self._reconcile_probe_cached(key):
            return
        try:
            sealed = await self._blockchain.get_sealed_governance_proposal(proposal.proposal_id, proposal.chain_id)
        except _OPS_ERRORS as e:
            logger.warning("chain height read-back probe failed for %s: %s", proposal.proposal_id, e)
            type(self)._reconcile_fail_cache[key] = time.monotonic() + _RECONCILE_FAIL_CACHE_SECONDS
            return
        if not sealed or sealed.get("block_height") is None:
            type(self)._reconcile_neg_cache[key] = time.monotonic() + _RECONCILE_NEG_CACHE_SECONDS
            return
        if not self._sealed_propose_matches_record(proposal, sealed):
            # Deliberately NOT cached: the answer is chain-final and will
            # never become matching, but a repeated probe costs nothing the
            # neg-cache does not already cost a heightless record, and a
            # transiently malformed view must not wedge the heal for good.
            return
        proposal.block_height = sealed["block_height"]
        proposal.tx_hash = proposal.tx_hash or sealed.get("tx_hash")
        if proposal.voting_ends_block is None:
            is_emergency = proposal.proposal_type == "emergency"
            voting_period = settings.emergency_voting_period_blocks if is_emergency else settings.voting_period_blocks
            proposal.voting_ends_block = sealed["block_height"] + voting_period
        self.session.add(proposal)
        await self.session.commit()
        logger.info(
            "Read lost PROPOSE answer back from chain for %s: height=%s",
            proposal.proposal_id,
            proposal.block_height,
        )

    _reconcile_neg_cache: dict[tuple[str | None, str], float] = {}
    _reconcile_fail_cache: dict[tuple[str | None, str], float] = {}

    async def _reconcile_executed_onchain(self, proposal: Proposal) -> Proposal:
        """Probe the chain for a sealed EXECUTE and stamp the row when found.

        Kept thin: the probe half is shared with list_proposals (which runs it
        bounded-concurrent and stamps serially).
        """
        sealed = await self._reconcile_probe_onchain(proposal)
        if not sealed or not sealed.get("executed"):
            return proposal
        return await self._stamp_executed_from_chain(proposal, sealed)

    async def _reconcile_probe_onchain(self, proposal: Proposal) -> dict[str, Any] | None:
        """Ask the node's sealed-proposal view whether an EXECUTE exists.

        A GOVERNANCE_EXECUTE submitted straight to the blockchain RPC seals
        without this service ever seeing it (prop_76855f71, 28 Oct), and the
        service row then reports ``active`` forever.

        Returns the sealed answer dict, or None when the proposal is already
        EXECUTED, still inside its voting window, answered "not executed"
        recently (negative cache), the probe failed, or the answer carries no
        execute. Failure-soft: an unreachable RPC or a missing record returns
        None — a list/get must never fail on a reconcile probe. Probe failures
        are cached only briefly (#2877) so a sick node is not hammered by
        every unauthenticated read, while recovery is still picked up fast.
        """
        if proposal.status == ProposalStatus.EXECUTED:
            return None
        voting_ends = proposal.voting_ends
        if voting_ends is not None:
            if voting_ends.tzinfo is None:
                voting_ends = voting_ends.replace(tzinfo=UTC)
            if datetime.now(UTC) < voting_ends:
                return None
        key = (proposal.chain_id, proposal.proposal_id)
        if self._reconcile_probe_cached(key):
            return None
        try:
            sealed = await self._blockchain.get_sealed_governance_proposal(proposal.proposal_id, proposal.chain_id)
        except _OPS_ERRORS as e:
            logger.warning("chain execute reconcile probe failed for %s: %s", proposal.proposal_id, e)
            # #2877: remember the failure briefly — without this every
            # unauthenticated list/get re-fires the probe at a sick node.
            type(self)._reconcile_fail_cache[key] = time.monotonic() + _RECONCILE_FAIL_CACHE_SECONDS
            return None
        if not sealed or not sealed.get("executed"):
            type(self)._reconcile_neg_cache[key] = time.monotonic() + _RECONCILE_NEG_CACHE_SECONDS
            return None
        return sealed

    @classmethod
    def _reconcile_probe_cached(cls, key: tuple[str | None, str]) -> bool:
        """True when a recent negative or failed probe answer covers ``key``.

        Sweeps expired entries from both class-level caches on every call —
        the service is built per request, so instance state would never
        survive to save a probe.
        """
        now = time.monotonic()
        for store in (cls._reconcile_neg_cache, cls._reconcile_fail_cache):
            for k, expiry in list(store.items()):
                if expiry <= now:
                    del store[k]
            if store.get(key, 0.0) > now:
                return True
        return False

    async def _has_successful_parameter_apply(self, proposal_id: str) -> bool:
        """True when an execution log records ``parameter_automation.applied``.

        #3249: the chain's sealed-EXECUTE verdict proves a tx exists, not
        that the parameter change landed — pre-fix executes relayed the tx
        before applying, so a failed apply still sealed an EXECUTE. The
        reconcile stamp must not promote such a row to EXECUTED.
        """
        return await self._prior_successful_automation(proposal_id) is not None

    async def _reconcile_stamp_blocked(self, proposal: Proposal) -> bool:
        """True when a sealed EXECUTE must NOT promote this row to EXECUTED.

        #3249: only parameter_change proposals with a real proposal_value
        # need apply evidence — degenerate rows without one keep the old
        # sealed-tx semantics.
        """
        # #3894: the slim list path defers proposal_value — load just that
        # column before reading it (async sessions cannot lazy-load).
        inspection = sa_inspect(proposal)
        if inspection is not None and "proposal_value" in inspection.unloaded:
            await self.session.refresh(proposal, attribute_names=["proposal_value"])
        if proposal.proposal_type != "parameter_change" or not proposal.proposal_value:
            return False
        return not await self._has_successful_parameter_apply(proposal.proposal_id)

    async def _stamp_executed_from_chain(self, proposal: Proposal, sealed: dict[str, Any]) -> Proposal:
        """Apply the chain's sealed-EXECUTE verdict to the row and log it.

        The status write is a conditional UPDATE (``status != executed``): two
        callers racing the same reconcile both see the sealed verdict, but only
        the winner's update lands and adds the ``reconcile`` log row — the
        loser just refreshes its view. A plain ORM assignment let both write
        and double the audit trail (GOV-LIST-RECONCILE-COST-1).
        """
        if await self._reconcile_stamp_blocked(proposal):
            # Sealed EXECUTE but no recorded apply — the change never landed.
            # Leave the row retryable (SUCCEEDED/ACTIVE/…) instead of stamping
            # a false EXECUTED; the honest failure stays visible.
            logger.warning(
                "chain execute reconcile skipped for %s: sealed EXECUTE but no successful parameter apply",
                proposal.proposal_id,
            )
            await self.session.refresh(proposal)
            return proposal
        height = sealed.get("execute_block_height")
        sealed_at = await self._sealing_block_time(proposal, int(height)) if height is not None else None
        metadata = (
            {**(proposal.proposal_metadata or {}), "execution_block_height": height}
            if height is not None
            else proposal.proposal_metadata
        )
        values: dict[str, Any] = {
            "status": ProposalStatus.EXECUTED,
            "execution_tx_hash": sealed.get("execute_tx_hash"),
        }
        if height is not None:
            values["proposal_metadata"] = metadata
        if sealed_at is not None:
            values["executed_at"] = sealed_at
        result = await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal.proposal_id,
                col(Proposal.status) != ProposalStatus.EXECUTED,
            )
            .values(**values)
        )
        # Test stubs and SELECT results carry no rowcount; only an explicit 0
        # means another writer already stamped the row.
        if getattr(result, "rowcount", None) == 0:
            await self.session.refresh(proposal)
            return proposal
        proposal.status = ProposalStatus.EXECUTED
        proposal.execution_tx_hash = sealed.get("execute_tx_hash")
        if height is not None:
            proposal.proposal_metadata = metadata
            if sealed_at is not None:
                proposal.executed_at = sealed_at
        self.session.add(
            ProposalExecutionLog(
                proposal_id=proposal.proposal_id,
                execution_step="reconcile",
                status="completed",
                result={
                    "execute_tx_hash": proposal.execution_tx_hash,
                    "execute_block_height": height,
                    "source": "chain transaction table (sealed-proposal)",
                },
            )
        )
        await self.session.commit()
        await self.session.refresh(proposal)
        return proposal

    async def _stamp_executed_after_execute(
        self,
        proposal_id: str,
        proposal: Proposal,
        execution_log: ProposalExecutionLog,
        *,
        tx_hash: str | None,
        block_height: int | None,
        automation_result: dict[str, Any] | None,
    ) -> Proposal:
        """Conditionally move a claimed proposal to EXECUTED (#1803, #2874)."""
        executed_at = datetime.now(UTC)
        metadata = proposal.proposal_metadata
        if block_height is not None:
            metadata = {
                **(proposal.proposal_metadata or {}),
                "execution_block_height": block_height,
            }
        values: dict[str, Any] = {
            "status": ProposalStatus.EXECUTED,
            "executed_at": executed_at,
        }
        if tx_hash:
            values["execution_tx_hash"] = tx_hash
        if block_height is not None:
            values["proposal_metadata"] = metadata
        stamp = await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal_id,
                col(Proposal.status) == ProposalStatus.EXECUTING,
            )
            .values(**values)
        )
        if getattr(stamp, "rowcount", None) == 0:
            await self.session.refresh(proposal)
            execution_log.status = "failed"
            execution_log.error_message = "proposal no longer in succeeded state (concurrent execute)"
            await self.session.commit()
            return proposal

        proposal.status = ProposalStatus.EXECUTED
        proposal.executed_at = executed_at
        if tx_hash:
            proposal.execution_tx_hash = tx_hash
        if block_height is not None:
            proposal.proposal_metadata = metadata

        await self.session.commit()

        execution_log.status = "completed"
        execution_log.result = {
            "executed_at": executed_at.isoformat(),
            "tx_hash": tx_hash,
            "parameter_automation": automation_result,
        }

        await self.session.commit()
        await self.session.refresh(proposal)
        return proposal

    async def _sealing_block_time(self, proposal: Proposal, height: int) -> datetime | None:
        """Timestamp of the block that sealed the EXECUTE, or None if unreadable —
        the status write stays honest without it rather than inventing a time."""
        try:
            block = await self._blockchain.get_block(height, proposal.chain_id)
            sealed_at = _parse_datetime((block or {}).get("timestamp"))
        except _OPS_ERRORS as e:
            logger.warning("chain execute reconcile could not read block %s for %s: %s", height, proposal.proposal_id, e)
            return None
        if sealed_at is not None and sealed_at.tzinfo is None:
            # The chain stores naive UTC timestamps.
            sealed_at = sealed_at.replace(tzinfo=UTC)
        return sealed_at

    @staticmethod
    def _validate_voting_window(proposal: Proposal, now: datetime) -> None:
        """#3246: bound a caller-chosen voting window.

        ``voting_starts`` must sit within a small skew of now (a far-future
        start hides the window; a far-past one corrupts the window math),
        and ``voting_ends - voting_starts`` must be at least the configured
        period's wall-clock equivalent and at most the configured maximum.
        Raises ValueError — the routes map it to 400.
        """
        starts = proposal.voting_starts
        ends = proposal.voting_ends
        if starts is None or ends is None:
            raise ValueError("voting_starts and voting_ends must both be set")
        if starts.tzinfo is None:
            starts = starts.replace(tzinfo=UTC)
        if ends.tzinfo is None:
            ends = ends.replace(tzinfo=UTC)
        skew = timedelta(seconds=settings.voting_window_start_skew_seconds)
        if abs(starts - now) > skew:
            raise ValueError(f"voting_starts must be within {int(skew.total_seconds())}s of now, got {starts.isoformat()}")
        window = ends - starts
        min_seconds = settings.min_voting_window_seconds or settings.voting_period_blocks * settings.block_time_seconds
        max_seconds = settings.max_voting_window_seconds
        if window.total_seconds() < min_seconds:
            raise ValueError(f"voting window {int(window.total_seconds())}s is below the minimum {min_seconds}s")
        if window.total_seconds() > max_seconds:
            raise ValueError(f"voting window {int(window.total_seconds())}s exceeds the maximum {max_seconds}s")

    @staticmethod
    def _apply_voting_window_rules(proposal: Proposal, now: datetime, *, caller_set_window: bool, is_emergency: bool) -> None:
        """Dispatch the voting-window rules for a new proposal.

        Emergency windows are server-overridden unconditionally; a normal
        proposal only gets bounded when the caller actually chose the window
        (#3246) — server-derived windows are trusted by construction.
        """
        if is_emergency:
            GovernanceService._apply_emergency_overrides(proposal, now)
        elif caller_set_window:
            GovernanceService._validate_voting_window(proposal, now)

    @staticmethod
    def _apply_emergency_overrides(proposal: Proposal, now: datetime) -> None:
        """v0.7.4: accelerated timelock/voting window for emergency proposals.

        Quorum is deliberately not set here — #3062 derives it from a supply
        snapshot for both proposal classes in ``_set_quorum_from_supply``;
        the old ``emergency_quorum_percent``-as-absolute-tokens assignment
        made emergencies *easier* than normal proposals.
        """
        proposal.voting_starts = now
        proposal.voting_ends = now + _voting_window(settings.emergency_voting_period_blocks)
        proposal.passing_threshold = settings.emergency_approval_percent / 100.0
        # Store emergency metadata
        proposal.proposal_metadata = {
            **proposal.proposal_metadata,
            "is_emergency": True,
            "emergency_timelock_blocks": settings.emergency_timelock_blocks,
            "normal_timelock_blocks": settings.timelock_blocks,
        }

    # Numeric(20,8) sentinel: unreachable by any real tally — applied when
    # the supply snapshot cannot be read so a proposal can never pass on an
    # unverifiable quorum (#3062).
    _QUORUM_UNREACHABLE = Decimal("999999999999")
    # #3250: bounds the lock so unstake_at can never overflow timedelta and
    # a zero-length lock (instant expiry, zero power) is refused outright.
    _MAX_LOCK_PERIOD_DAYS = 3650

    async def _set_quorum_from_supply(self, proposal: Proposal, is_emergency: bool) -> None:
        """#3062: quorum is a fraction of circulating supply — the same
        formula for normal and emergency proposals (emergency uses the
        higher percent). Replaces the inverted pair this used to produce:
        emergency stored the *percent* (80) as an absolute token count
        while normal proposals kept a flat 1,000,000 default.

        Fail-closed: an unreadable supply leaves an unreachable quorum
        rather than a passable one. The snapshot height/timestamp and the
        supply figure used are recorded on the proposal for audit.
        """
        pct = settings.emergency_quorum_percent if is_emergency else settings.quorum_percent
        try:
            supply = await self._blockchain.get_circulating_supply(proposal.chain_id)
        except _OPS_ERRORS as e:
            logger.warning(
                "circulating-supply query failed for proposal %s; quorum set unreachable: %s",
                proposal.proposal_id,
                e,
            )
            proposal.quorum_required = self._QUORUM_UNREACHABLE
            proposal.proposal_metadata = {
                **(proposal.proposal_metadata or {}),
                "quorum_supply_error": str(e),
            }
            return
        # #4387: a reply that carries no usable circulating figure is as
        # unreadable as a transport failure — ``or "0"`` used to turn a
        # missing/null/zero ``circulating_ait`` into quorum_required = 0,
        # which one yes vote satisfies. Mirror _early_close_irreversible,
        # which already refuses circulating <= 0.
        circulating = _usable_circulating_ait(supply)
        if circulating is None:
            logger.warning(
                "circulating-supply reply for proposal %s has no usable circulating_ait; quorum set unreachable",
                proposal.proposal_id,
            )
            proposal.quorum_required = self._QUORUM_UNREACHABLE
            proposal.proposal_metadata = {
                **(proposal.proposal_metadata or {}),
                "quorum_supply_error": f"missing/non-positive circulating_ait in reply: {supply!r}"[:500],
            }
            return
        height = supply.get("height") if isinstance(supply, dict) else None
        proposal.quorum_required = (circulating * Decimal(str(pct)) / Decimal(100)).quantize(Decimal("0.00000001"))
        if height is not None:
            proposal.snapshot_block = int(height)
        proposal.snapshot_timestamp = datetime.now(UTC).replace(tzinfo=None)
        proposal.proposal_metadata = {
            **(proposal.proposal_metadata or {}),
            "quorum_circulating_ait": str(circulating),
            "quorum_percent": pct,
        }

    async def _ensure_governance_profile(self, user_id: str) -> None:
        """Auto-create a governance profile for a user if one does not
        already exist (fresh databases start with an empty profile table)."""
        existing_profile = await self.get_profile(user_id)
        if existing_profile is None:
            # #3251: profiles created before profile_id==user_id carry a
            # generated gov_* id — match on the unique user_id column too,
            # or the INSERT below hits the user_id constraint (500).
            stmt = select(GovernanceProfile).where(GovernanceProfile.user_id == user_id)
            result = await self.session.execute(stmt)
            existing_profile = result.scalars().first()
            if existing_profile is not None and existing_profile.profile_id != user_id:
                # Re-key the legacy id to the address. No vote/proposal can
                # reference the gov_* id — every write path 500'd on the
                # user_id conflict before this fix — so the PK update is safe.
                existing_profile.profile_id = user_id
                self.session.add(existing_profile)
                await self.session.commit()
        if existing_profile:
            return
        await self.session.execute(
            text(
                """INSERT INTO governance_profiles
                (profile_id, user_id, role, voting_power, delegated_power, total_votes_cast, proposals_created, proposals_passed, delegate_to, joined_at, last_voted_at)
                VALUES (:profile_id, :user_id, 'MEMBER', 0, 0, 0, 0, 0, NULL, CURRENT_TIMESTAMP, NULL)
                ON CONFLICT DO NOTHING"""
            ),
            {"profile_id": user_id, "user_id": user_id},
        )
        await self.session.commit()

    @staticmethod
    def _assert_voting_window(proposal_status: Proposal, vote_proposal_id: str) -> None:
        """Reject votes outside the proposal's voting window (mirrors
        close_proposal's tz handling)."""
        now = datetime.now(UTC)
        for bound, too_late in (
            (proposal_status.voting_starts, False),
            (proposal_status.voting_ends, True),
        ):
            if bound.tzinfo is None:
                bound = bound.replace(tzinfo=UTC)
            if (too_late and now > bound) or (not too_late and now < bound):
                verb = "has ended" if too_late else "has not started"
                raise ValueError(f"Voting period {verb} for proposal {vote_proposal_id}")

    def _verify_signed_propose_tx(self, proposal: Proposal, proposal_data: dict[str, Any], signed_tx: Any) -> None:
        """Pure verification of a client-signed PROPOSE against the record
        (#5119 binding, #5127 ordering).

        Runs BEFORE the record is committed: a mismatch is caller error and
        refuses the creation with nothing stored. Kept free of chain/DB IO
        so the ordering 'verify, then commit, then relay' holds — the relay
        is the only fallible step and it happens after the record exists.
        """
        from aitbc.governance.onchain import resolve_execution_payload

        proposer_address = proposal_data.get("proposer_address", "")
        expected_parameters = proposal.proposal_value if isinstance(proposal.proposal_value, dict) else {}
        self._verify_client_signed_tx(
            signed_tx,
            "GOVERNANCE_PROPOSE",
            proposer_address,
            {
                "proposal_id": proposal.proposal_id,
                "proposer": proposer_address,
                "chain_id": proposal.chain_id,
                "title": proposal.title,
                "description": proposal.description,
                "proposal_type": proposal.proposal_type,
                "parameters": expected_parameters,
                "execution_payload": resolve_execution_payload(proposal.proposal_type, proposal.execution_payload),
            },
        )

    async def _submit_proposal_onchain(
        self, proposal: Proposal, proposal_data: dict[str, Any], signed_tx: Any, is_emergency: bool
    ) -> bool:
        """Best-effort on-chain GOVERNANCE_PROPOSE submission. Returns True
        when the submission failed (proposal keeps no block height)."""
        if not settings.enable_onchain_submission:
            return False
        if signed_tx is not None:
            try:
                result = await self._blockchain.submit_signed_governance_tx(signed_tx)
                proposal.tx_hash = result.get("tx_hash") or result.get("transaction_hash")
                proposal.block_height = result.get("block_height")
                if proposal.block_height is not None:
                    voting_period = settings.emergency_voting_period_blocks if is_emergency else settings.voting_period_blocks
                    proposal.voting_ends_block = proposal.block_height + voting_period
            except _OPS_ERRORS as e:
                import logging

                logging.getLogger(__name__).warning(
                    "Client-signed GOVERNANCE_PROPOSE submission failed for %s: %s — proposal has no "
                    "recorded block height and will be refused execution while "
                    "require_execution_timelock is set",
                    proposal.proposal_id,
                    e,
                )
                return True
            return False
        if not settings.proposer_private_key:
            return False
        try:
            from aitbc.governance.onchain import build_proposal_tx, resolve_execution_payload
            from aitbc.governance.types import ProposalData

            proposer_address = proposal_data.get("proposer_address", "")
            proposal_data_obj = ProposalData(
                proposal_id=proposal.proposal_id,
                proposer=proposer_address,
                title=proposal.title,
                description=proposal.description,
                proposal_type=proposal.proposal_type,
                parameters=proposal.proposal_value,
            )
            payload = build_proposal_tx(proposal_data_obj)
            # #4767: v13 binds EXECUTE to the PROPOSE-sealed execution_payload.
            # The record's field (set by the caller body) is resolved here so
            # non-parameter_change proposals seal an explicit action instead
            # of defaulting into a parameter change the apply step rejects.
            payload["execution_payload"] = resolve_execution_payload(
                proposal.proposal_type, proposal.execution_payload, proposal.proposal_value
            )
            result = await self._blockchain.submit_governance_tx(
                tx_type="GOVERNANCE_PROPOSE",
                sender=proposer_address,
                private_key=settings.proposer_private_key,
                payload=payload,
                chain_id=proposal.chain_id,
            )
            # The node's /rpc/transaction response uses transaction_hash
            # (mempool admission); tx_hash is accepted as a fallback for
            # peers that already return the mined form.
            proposal.tx_hash = result.get("tx_hash") or result.get("transaction_hash")
            proposal.block_height = result.get("block_height")
            # V23-18: record where voting closes, so the execution timelock can run
            # from the end of voting rather than from proposal creation. Captured now
            # because the voting-period setting may differ by the time this proposal
            # is executed.
            if proposal.block_height is not None:
                voting_period = settings.emergency_voting_period_blocks if is_emergency else settings.voting_period_blocks
                proposal.voting_ends_block = proposal.block_height + voting_period
        except _OPS_ERRORS as e:
            # On-chain submission stays best-effort: a chain hiccup must not stop a
            # proposal being recorded. It does, however, leave the proposal without a
            # block height — and execute_proposal refuses to execute such a proposal,
            # because the timelock cannot be verified without one. Warn accordingly.
            import logging

            logging.getLogger(__name__).warning(
                "On-chain GOVERNANCE_PROPOSE submission failed for %s: %s — proposal has no "
                "recorded block height and will be refused execution while "
                "require_execution_timelock is set",
                proposal.proposal_id,
                e,
            )
            return True
        return False

    async def _submit_vote_onchain(self, vote: Vote, vote_data: dict[str, Any], signed_tx: Any, voter_address: str) -> None:
        """Best-effort on-chain GOVERNANCE_VOTE submission (client-signed or
        proposer-key); failures are logged, never raised."""
        if not settings.enable_onchain_submission:
            return
        if signed_tx is not None:
            try:
                voting_power = await self._blockchain.get_voting_power(voter_address, vote.chain_id)
                self._verify_client_signed_tx(
                    signed_tx,
                    "GOVERNANCE_VOTE",
                    voter_address,
                    {
                        "proposal_id": vote.proposal_id,
                        "voter": voter_address,
                        "vote_type": str(vote.vote_type),
                        "voting_power": voting_power,
                        "chain_id": vote.chain_id,
                    },
                )
                vote.voting_power = voting_power
                vote.power_at_snapshot = voting_power
                result = await self._blockchain.submit_signed_governance_tx(signed_tx)
                vote.tx_hash = result.get("tx_hash") or result.get("transaction_hash")
                vote.block_height = result.get("block_height")
            except _OPS_ERRORS as e:
                import logging

                logging.getLogger(__name__).warning(
                    "Client-signed GOVERNANCE_VOTE submission failed for %s: %s",
                    vote.proposal_id,
                    e,
                )
            return
        if not settings.proposer_private_key:
            return
        try:
            from aitbc.governance.onchain import build_vote_tx
            from aitbc.governance.types import VoteData

            # Query on-chain balance for voting power snapshot
            voting_power = await self._blockchain.get_voting_power(voter_address, vote.chain_id)
            vote.voting_power = voting_power
            vote.power_at_snapshot = voting_power

            vote_data_obj = VoteData(
                proposal_id=vote.proposal_id,
                voter=voter_address,
                vote_type=str(vote.vote_type),
                voting_power=float(voting_power),
                reason=vote.reason or "",
                chain_id=vote.chain_id,
            )
            payload = build_vote_tx(vote_data_obj)
            result = await self._blockchain.submit_governance_tx(
                tx_type="GOVERNANCE_VOTE",
                sender=voter_address,
                private_key=settings.proposer_private_key,
                payload=payload,
                chain_id=vote.chain_id,
            )
            vote.tx_hash = result.get("tx_hash") or result.get("transaction_hash")
            vote.block_height = result.get("block_height")
        except _OPS_ERRORS as e:
            import logging

            logging.getLogger(__name__).warning("On-chain GOVERNANCE_VOTE submission failed: %s", e)

    @staticmethod
    def _validate_parameter_change_target(proposal_data: dict[str, Any]) -> None:
        """#3249: a parameter_change can only execute through the target
        service's apply API — poolhub/market. "blockchain" (manual config)
        and unknown targets can never apply, so the proposal could only
        ever end as a sealed EXECUTE with no effect; reject at creation.
        """
        if proposal_data.get("proposal_type") != "parameter_change":
            return
        target = (proposal_data.get("proposal_value") or {}).get("target_service")
        if target not in ("poolhub", "market"):
            raise ValueError(
                f"parameter_change requires proposal_value.target_service in ('poolhub', 'market'); got {target!r}"
            )

    @staticmethod
    def _validate_parameter_change_has_value(proposal_data: dict[str, Any]) -> None:
        """#5194: a parameter_change naming no value is refused at creation.

        The resolved payload of a valueless parameter_change is ``{}`` — and
        an empty record is what skipped every execute-path consistency check
        (the audit's way 2). Runs after canonicalization so every value
        source counts: an explicit ``execution_payload.value``,
        ``proposal_value.new_value`` resolved into the chain contract, zero
        and false included. Only a missing or null value refuses — both are
        builder-rejected at EXECUTE anyway, so nothing legitimate is lost.
        """
        if proposal_data.get("proposal_type") != "parameter_change":
            return
        payload = proposal_data.get("execution_payload")
        payload = payload if isinstance(payload, dict) else {}
        if "value" not in payload or payload["value"] is None:
            raise ValueError(
                "parameter_change requires a value — execution_payload.value or "
                "proposal_value.new_value (zero/false are values; missing or null is not). "
                "A parameter change nothing can execute is not a proposal (#5194)"
            )

    @staticmethod
    def _validate_execution_payload_type_consistency(proposal_data: dict[str, Any]) -> None:
        """#5119: a chain parameter change must always be shown as one.

        The chain applies any execution_payload whose action reads
        ``parameter_change`` when the EXECUTE seals — regardless of the
        proposal type voters see. A ``general`` (or any other non-
        parameter_change) proposal carrying an explicit parameter_change
        action is a chain change hiding behind a record-only type; refuse
        it at creation. Absent actions are safe by construction:
        resolve_execution_payload stamps the proposal type itself, which
        the apply treats as a record-only execution.
        """
        if proposal_data.get("proposal_type") == "parameter_change":
            return
        payload = proposal_data.get("execution_payload")
        if isinstance(payload, dict) and payload.get("action") == "parameter_change":
            raise ValueError(
                "execution_payload action 'parameter_change' requires proposal_type "
                "'parameter_change' — a chain parameter change must be shown as one (#5119)"
            )

    @staticmethod
    def _validate_parameter_change_single_change(proposal_data: dict[str, Any]) -> None:
        """#5159: a parameter_change carries exactly one change.

        The service-side setting lives in ``proposal_value``
        (``parameter_name``/``new_value``), the chain-side change in the
        execution payload (``parameter``/``value``) — and both are
        applied: the target service applies the record, the chain applies
        the payload. Nothing in #5119's type-consistency check compared
        the two for a ``parameter_change`` itself, so one proposal could
        show a market setting to the voter while rewriting a chain
        parameter underneath. When both fields name a parameter or a
        value, they must agree — pairwise. A side that stays silent names
        nothing and cannot conflict: the resolution derives the payload's
        keys from the record, which is one change by construction, and a
        payload that names no parameter carries no chain change at all.
        """
        if proposal_data.get("proposal_type") != "parameter_change":
            return
        payload = proposal_data.get("execution_payload")
        value = proposal_data.get("proposal_value")
        if not isinstance(payload, dict) or not isinstance(value, dict):
            return
        ep_param, pv_param = payload.get("parameter"), value.get("parameter_name")
        if ep_param is not None and pv_param is not None and str(ep_param) != str(pv_param):
            raise ValueError(
                f"execution_payload names another parameter ({ep_param!r}) than proposal_value "
                f"({pv_param!r}) — a parameter_change carries exactly one change (#5159)"
            )
        if "value" in payload and "new_value" in value:
            ep_value, pv_value = payload["value"], value["new_value"]
            if isinstance(ep_value, (int, float, Decimal)) and isinstance(pv_value, (int, float, Decimal)):
                mismatch = Decimal(str(ep_value)) != Decimal(str(pv_value))
            else:
                mismatch = ep_value != pv_value
            if mismatch:
                raise ValueError(
                    f"execution_payload value does not match proposal_value.new_value "
                    f"({ep_value!r} vs {pv_value!r}) — a parameter_change carries exactly one change (#5159)"
                )

    async def create_proposal(self, proposal_data: dict[str, Any]) -> Proposal:
        """Create a new proposal.

        When on-chain submission is enabled (``enable_onchain_submission``),
        submits a GOVERNANCE_PROPOSE transaction to the blockchain and stores
        the resulting tx_hash and block_height on the proposal.

        v0.7.4: Emergency proposals get an accelerated timelock (4h vs 24h),
        shorter voting period (2h vs 4h), and higher quorum (80% vs 30%).
        """
        for key in ("voting_starts", "voting_ends", "created_at", "executed_at", "snapshot_timestamp", "execution_timestamp"):
            if key in proposal_data and proposal_data[key] is not None:
                proposal_data[key] = _parse_datetime(proposal_data[key])

        # Client-signed on-chain submission (GAP-50): the caller's wallet signs
        # the GOVERNANCE_PROPOSE tx; this service verifies and relays it. Kept
        # out of the model kwargs — signed_tx is not a Proposal column.
        signed_tx = proposal_data.pop("signed_tx", None)

        dropped = sorted(set(proposal_data) - _PROPOSAL_CALLER_FIELDS)
        if dropped:
            logger.info("create_proposal ignoring non-caller fields: %s", ", ".join(dropped))
        proposal_data = {k: v for k, v in proposal_data.items() if k in _PROPOSAL_CALLER_FIELDS}
        self._validate_parameter_change_target(proposal_data)
        self._validate_execution_payload_type_consistency(proposal_data)
        self._validate_parameter_change_single_change(proposal_data)
        # #3246: remember whether the caller chose the voting window — only
        # then is it bounded; server-derived windows are trusted by
        # construction. Captured before setdefault fills the missing side.
        # #5120: canonicalize the execution_payload into the chain-contract shape
        # at record time — resolve adds the parameter/value keys a default
        # params-shaped payload lacks. The record then carries exactly what the
        # PROPOSE seals, so #5118's voted-payload equality check at execute time
        # sees record == sealed by construction, and what voters read is what
        # executes. Idempotent: an explicit chain-shape payload passes through.
        proposal_data["execution_payload"] = _canonicalize_execution_payload(proposal_data)
        self._validate_parameter_change_has_value(proposal_data)
        caller_set_window = bool({"voting_starts", "voting_ends"} & set(proposal_data))
        # Required model fields with no default must exist before
        # Proposal(**data); mirror the defaults applied below.
        now = datetime.now(UTC)
        proposal_data.setdefault("voting_starts", now)
        proposal_data.setdefault("voting_ends", now + _voting_window(settings.voting_period_blocks))

        # Auto-create a governance profile for the proposer if one does not
        # already exist. The CLI passes the node/agent ID as the proposer, and
        # the profile table is otherwise empty on a fresh database.
        proposer_id = proposal_data.get("proposer_id") or "anonymous"
        await self._ensure_governance_profile(proposer_id)

        proposal = Proposal(**proposal_data)
        # Ensure chain_id is set. If the proposal body did not provide one, the
        # model default is "ait-hub", which may not match the blockchain service's
        # fully-qualified chain id. Use the service default so block-height and
        # timelock queries resolve to the correct chain database.
        proposal.chain_id = settings.default_chain_id or proposal.chain_id

        # Set voting period if not already provided
        now = datetime.now(UTC)
        if not proposal.voting_starts:
            proposal.voting_starts = now
        if not proposal.voting_ends:
            proposal.voting_ends = now + _voting_window(settings.voting_period_blocks)

        # v0.7.4: Emergency proposal fast-track (+ #3246 window bounds)
        is_emergency = proposal.proposal_type == "emergency"
        self._apply_voting_window_rules(proposal, now, caller_set_window=caller_set_window, is_emergency=is_emergency)
        # #3062: quorum is a supply fraction for both classes — set after the
        # emergency overrides so nothing can leave the inverted defaults.
        await self._set_quorum_from_supply(proposal, is_emergency)

        # Proposals are immediately active so they can be voted on and closed.
        if proposal.status == ProposalStatus.DRAFT:
            proposal.status = ProposalStatus.ACTIVE

        # #3245: _PROPOSAL_CALLER_FIELDS drops ``proposer_address``, but the
        # on-chain submission needs the acting address — with it filtered out,
        # both the client-signed verify and the service-signed sender check
        # saw "" and every on-chain PROPOSE failed while the proposal was
        # still stored ACTIVE with no block height (unexecutable under
        # require_execution_timelock). Both routes bind ``proposer_id`` to
        # the request-signing caller, so it is the actor address here.
        proposal_data["proposer_address"] = proposal.proposer_id or ""
        # #5127: verify FIRST (pure — a mismatch refuses with nothing
        # stored, the #5119 contract), then commit the record, then relay.
        # The pre-#5127 order — relay first, commit at the end — meant a
        # hard stop in between left a sealed PROPOSE no record exists for:
        # nobody can vote on it, close it, or find it in the service. The
        # inverse gap this ordering opens (a committed record whose PROPOSE
        # never went out) is visible, votable, closeable — and heightless,
        # so the timelock refuses its execution until the read-back heals it.
        if signed_tx is not None:
            self._verify_signed_propose_tx(proposal, proposal_data, signed_tx)

        self.session.add(proposal)
        await self.session.commit()

        submission_failed = await self._submit_proposal_onchain(proposal, proposal_data, signed_tx, is_emergency)

        # V23-18 off-chain fallback: the mempool-admission response carries no
        # block_height even when on-chain submission succeeds, so a proposal
        # still missing a height — submission off, or on but the tx is only
        # queued — queries the chain directly and records voting_ends_block so
        # the timelock can be measured from the end of voting. A submission that
        # *failed* is deliberately excluded: its missing heights are what block
        # the proposal from executing while require_execution_timelock is set.
        if proposal.block_height is None and not submission_failed:
            try:
                proposal.block_height = await self._blockchain.get_block_height(proposal.chain_id)
                voting_period = settings.emergency_voting_period_blocks if is_emergency else settings.voting_period_blocks
                proposal.voting_ends_block = proposal.block_height + voting_period
                logger.info(
                    "Recorded off-chain block height for proposal %s: height=%s, voting_ends_block=%s",
                    proposal.proposal_id,
                    proposal.block_height,
                    proposal.voting_ends_block,
                )
            except _OPS_ERRORS as e:
                logger.warning(
                    "Could not record off-chain block height for proposal %s: %s",
                    proposal.proposal_id,
                    e,
                )

        # Chain fields (tx_hash/block_height/voting_ends_block) were set on
        # the ORM object after the record commit — persist them in a second
        # write. A hard stop before this commit still leaves the record
        # committed, heightless — the read-back in the reconcile heals it.
        self.session.add(proposal)
        await self.session.commit()
        await self.session.refresh(proposal)
        return proposal

    async def _stamp_voting_end_anchor_at_close(self, proposal: Proposal) -> None:
        """Best-effort anchor stamp at close time (#5122).

        A close at-or-after the wall-clock end is an observation past the real
        end of voting — usually the first the service makes — so the timelock
        anchor lands here rather than at the execution attempt, where it would
        restart the full delay. Never blocks the close: a chain failure only
        means the anchor waits for the sweep or the execution self-heal.
        """
        try:
            close_height = await self._blockchain.get_block_height(proposal.chain_id)
            await self._record_voting_end_height(proposal, close_height)
            logger.info(
                "Recorded real voting-end height at close for proposal %s: %s",
                proposal.proposal_id,
                close_height,
            )
        except _OPS_ERRORS as e:
            logger.warning(
                "Could not record real voting-end height at close for proposal %s: %s",
                proposal.proposal_id,
                e,
            )

    async def close_proposal(self, proposal_id: str) -> Proposal:
        """Close an active proposal and tally the result.

        A proposal succeeds when the total participation is at least the
        configured quorum and the approval rate (yes / (yes + no)) meets or
        exceeds the passing threshold. Abstain votes count toward quorum but
        not toward the approval rate.

        If the voting period has ended and the quorum/approval was not met,
        the proposal is marked ``defeated``. If the voting period is still open
        and neither condition is met, closing raises ``ValueError``.
        """
        proposal = await self.get_proposal(proposal_id)
        if not proposal:
            raise ValueError(f"Proposal not found: {proposal_id}")
        # #1646: EXPIRED means the voting window ended unswept/uncalled — it is
        # still closable; the tally below resolves it to SUCCEEDED/DEFEATED.
        if proposal.status not in (ProposalStatus.ACTIVE, ProposalStatus.EXPIRED):
            raise ValueError(f"Proposal must be active to close; current status: {proposal.status}")

        # #3062: re-verify every vote's backing at close — stake power is only
        # real while the wallet still holds the tokens, so cast-time weight is
        # capped at each address's current backed power. A chain failure
        # aborts the close (retryable) rather than zeroing real votes.
        # #5123: the re-verification is computed WITHOUT WRITING first — a
        # close can still be refused below (window open, outcome reversible),
        # and a refused close must leave votes and tally unchanged. The
        # weights are persisted only on the paths that actually close the
        # proposal; until then the cast-time rows stand, so a vote cut at a
        # voter's brief low-balance moment counts its restored backing when
        # the real close comes.
        backing = await self._compute_reverified_backing(proposal)

        now = datetime.now(UTC)
        voting_ends = proposal.voting_ends
        if voting_ends.tzinfo is None:
            voting_ends = voting_ends.replace(tzinfo=UTC)
        voting_ended = now >= voting_ends

        yes = backing["yes"]
        no = backing["no"]
        abstain = backing["abstain"]
        total_votes = yes + no + abstain

        quorum_met = total_votes >= proposal.quorum_required
        decisive_votes = yes + no
        approval_rate = (yes / decisive_votes) if decisive_votes > 0 else Decimal("0")
        threshold_met = approval_rate >= Decimal(str(proposal.passing_threshold))

        # V23-18: off-chain proposals may not have voting_ends_block set yet if the
        # creation-time block height query failed. Try once more at close time so the
        # execution timelock has an anchor. Failure here is logged but does not prevent
        # closing; execute_proposal will still refuse to run without the block.
        if proposal.voting_ends_block is None:
            try:
                proposal.voting_ends_block = await self._blockchain.get_block_height(proposal.chain_id)
                await self.session.commit()
                logger.info(
                    "Recorded voting_ends_block at close for proposal %s: %s",
                    proposal.proposal_id,
                    proposal.voting_ends_block,
                )
            except _OPS_ERRORS as e:
                logger.warning(
                    "Could not record voting_ends_block at close for proposal %s: %s",
                    proposal.proposal_id,
                    e,
                )

        # #5122: closing at-or-after the wall-clock end is an observation past the
        # real end of voting — stamp the timelock anchor if nobody has yet. Close
        # is often the first post-end pass over the proposal; without this the
        # anchor would wait for the execution attempt and restart the full delay
        # there. Best-effort: a chain failure here never blocks the close.
        # Early closes (mathematically irreversible outcomes) deliberately do NOT
        # stamp — voting has not ended, so anchoring now would start the timelock
        # before the moment it protects.
        if voting_ended and proposal.voting_ended_height is None:
            await self._stamp_voting_end_anchor_at_close(proposal)

        if quorum_met and threshold_met:
            # #3063: before voting_ends a proposal may close succeeded only
            # when the outcome is mathematically irreversible — every
            # remaining unit of stake-backed power voting against still
            # leaves approval above threshold. Otherwise the window stands
            # and the close is refused like any other open vote.
            if not voting_ended and not await self._early_close_irreversible(proposal, backing=backing):
                raise ValueError(
                    f"Voting still open for proposal {proposal_id}: quorum and approval are met "
                    "but the outcome is not mathematically irreversible — close after voting_ends"
                )
            await self._persist_reverified_backing(proposal, backing)
            updated = await self.update_proposal_status(proposal_id, ProposalStatus.SUCCEEDED)
            return updated if updated is not None else proposal

        if not voting_ended:
            raise ValueError(
                f"Voting still open and quorum/approval not yet met: "
                f"{total_votes} / {proposal.quorum_required} votes, "
                f"{approval_rate:.2%} approval (threshold {proposal.passing_threshold:.0%})"
            )

        await self._persist_reverified_backing(proposal, backing)
        updated = await self.update_proposal_status(proposal_id, ProposalStatus.DEFEATED)
        return updated if updated is not None else proposal

    async def _early_close_irreversible(self, proposal: Proposal, *, backing: dict[str, Decimal] | None = None) -> bool:
        """#3063: True only when no future tally can flip this proposal's
        outcome — even if every still-uncommitted unit of stake-backed power
        voted AGAINST, ``yes / (yes + no)`` would still meet the passing
        threshold. (Quorum, once met, can only grow — additional votes of any
        type raise the total.)

        The bound: per-address power is ``token_balance + 2×min(staked,
        balance)`` and ``token_balance`` has no writer, so total castable
        power is at most ``2 × circulating supply`` (#3062 backing caps make
        that bound real). Future votes add at most ``2×circulating − cast``
        weight, all AGAINST in the worst case — which collapses the check to
        ``yes >= threshold × (2×circulating − abstain)``. Supply is re-read
        fresh at close; an unreadable or nonpositive figure fails closed —
        no early close.
        """
        try:
            supply = await self._blockchain.get_circulating_supply(proposal.chain_id)
        except _OPS_ERRORS:
            return False
        circulating = _usable_circulating_ait(supply)
        if circulating is None:
            return False
        yes = backing["yes"] if backing is not None else proposal.yes_votes
        no = backing["no"] if backing is not None else proposal.no_votes
        abstain = backing["abstain"] if backing is not None else proposal.votes_abstain
        cast = yes + no + abstain
        remaining = max(Decimal("0"), circulating * 2 - cast)
        decisive_worst = yes + no + remaining
        if decisive_worst <= 0:
            return False
        return (yes / decisive_worst) >= Decimal(str(proposal.passing_threshold))

    async def _compute_reverified_backing(self, proposal: Proposal) -> dict[str, Any]:
        """#3062/#5123: compute each vote's close-time weight — PURE, no writes.

        Returns ``{"yes", "no", "abstain", "weights": [(vote, effective)]}``.
        The cap input is the cast-time power (``power_at_snapshot``, falling
        back to ``voting_power_used`` for rows predating the column) — never
        the previously ratcheted figure — so a weight cut at a voter's brief
        low-balance moment heals when the balance is back, and the persisted
        write (``_persist_reverified_backing``) is idempotent rather than a
        ratchet. Raises ``_OPS_ERRORS`` on an unreadable chain before
        anything is written — ``close_proposal`` callers retry rather than
        settle on a guess.
        """
        votes = await self.list_votes(proposal_id=proposal.proposal_id)
        result: dict[str, Any] = {"yes": Decimal("0"), "no": Decimal("0"), "abstain": Decimal("0"), "weights": []}
        if not votes:
            return result
        remaining: dict[str, Decimal] = {}
        # #3252: backed/delegation lookups are cached across the whole pass —
        # a delegate-heavy tally would otherwise re-query the chain once per
        # incoming delegation per voter.
        power_cache: dict[tuple[str, str], Decimal] = {}
        yes = no = abstain = Decimal("0")
        for vote in votes:
            # voter_address is the address the weight was computed from
            # (#3062); rows predating the column fall back to voter_id, which
            # is the address in the canonical signed-vote flow.
            address = str(vote.voter_address or vote.voter_id or "")
            key = address.lower()
            if key not in remaining:
                remaining[key] = await self._current_backed_power(address, _cache=power_cache)
            cast_power = Decimal(vote.power_at_snapshot or 0) or Decimal(vote.voting_power_used or 0)
            effective = min(cast_power, remaining[key])
            remaining[key] -= effective
            result["weights"].append((vote, effective))
            if vote.vote_type == VoteType.FOR:
                yes += effective
            elif vote.vote_type == VoteType.AGAINST:
                no += effective
            elif vote.vote_type == VoteType.ABSTAIN:
                abstain += effective
        result["yes"] = yes
        result["no"] = no
        result["abstain"] = abstain
        return result

    async def _persist_reverified_backing(self, proposal: Proposal, backing: dict[str, Any]) -> None:
        """Write the computed close-time weights and rebuilt tallies.

        Runs only on paths that actually close the proposal (#5123) — a
        refused close leaves votes and tally unchanged.
        """
        for vote, effective in backing["weights"]:
            vote.voting_power_used = effective
            vote.vote_weight = effective
        proposal.yes_votes = backing["yes"]
        proposal.votes_for = backing["yes"]
        proposal.no_votes = backing["no"]
        proposal.votes_against = backing["no"]
        proposal.votes_abstain = backing["abstain"]
        await self.session.commit()

    async def recover_stranded_executions(self) -> dict[str, int]:
        """Release or stamp EXECUTING rows whose execute died mid-flight (#5126).

        The #2874 claim flips a row to EXECUTING before any side effect; only
        the in-flight exception path flips it back. A kill, crash or cancelled
        request never reaches that path and the row stranded forever — close,
        execute and the expiry sweep all leave EXECUTING alone. Past
        ``settings.execution_claim_recovery_seconds`` this pass checks the
        chain and settles every outcome:

        - EXECUTE sealed -> stamp EXECUTED through the same machinery the
          read-path reconcile uses (sealed-truth wins, always);
        - relayed hash still pending in the mempool -> leave the row alone,
          whatever the age — the execution may yet seal;
        - nothing anywhere (never relayed, or evicted without sealing) ->
          release the claim back to SUCCEEDED so a retry can run, recording
          the release in the execution log.

        Pre-fix rows carry NULL ``execution_claimed_at`` — they are the
        stranded backlog this recovery exists to heal, so NULL is immediately
        eligible; every outcome is probe-gated, so a live mid-execution row
        is never touched (its hash is pending or its execute seals). A probe
        failure skips the row — unknown never rolls back.
        """
        stats = {"scanned": 0, "stamped": 0, "released": 0, "pending": 0, "probe_errors": 0, "skipped": 0}
        try:
            rows = (
                (await self.session.execute(select(Proposal).where(col(Proposal.status) == ProposalStatus.EXECUTING)))
                .scalars()
                .all()
            )
        except _OPS_ERRORS as e:  # a sweep must never crash the loop
            logger.warning("execution recovery scan failed: %s", e)
            stats["probe_errors"] += 1
            return stats
        now = datetime.now(UTC)
        limit = settings.execution_claim_recovery_seconds
        for proposal in rows:
            await self._recover_one_stranded_row(proposal, now, limit, stats)
        return stats

    async def _recover_one_stranded_row(self, proposal: Proposal, now: datetime, limit: int, stats: dict[str, int]) -> None:
        """One EXECUTING row's recovery decision — extracted from the sweep
        so the per-row branch tree stays under the complexity ratchet."""
        claimed_at = proposal.execution_claimed_at
        if claimed_at is not None:
            if claimed_at.tzinfo is None:
                claimed_at = claimed_at.replace(tzinfo=UTC)
            if (now - claimed_at).total_seconds() < limit:
                stats["skipped"] += 1
                return
        stats["scanned"] += 1
        try:
            sealed = await self._blockchain.get_sealed_governance_proposal(proposal.proposal_id, proposal.chain_id)
        except _OPS_ERRORS as e:
            logger.warning("execution recovery probe failed for %s: %s", proposal.proposal_id, e)
            stats["probe_errors"] += 1
            return
        if sealed and sealed.get("executed"):
            await self._stamp_executed_from_chain(proposal, sealed)
            stats["stamped"] += 1
            return
        tx_hash = proposal.execution_tx_hash
        if tx_hash:
            try:
                tx = await self._blockchain.get_transaction(tx_hash, proposal.chain_id)
            except _OPS_ERRORS as e:
                logger.warning("execution recovery tx probe failed for %s: %s", proposal.proposal_id, e)
                stats["probe_errors"] += 1
                return
            if tx is not None and tx.get("state") == "pending":
                stats["pending"] += 1
                return
            if tx is not None and tx.get("status") == "confirmed":
                # Sealed but absent from the sealed-proposal view — a
                # race or a cross-submission; the next pass's probe
                # converges it, never a rollback candidate.
                stats["pending"] += 1
                return
        # Nothing anywhere: never relayed, or evicted without sealing.
        await self._release_stranded_execution(proposal)
        stats["released"] += 1

    async def _release_stranded_execution(self, proposal: Proposal) -> None:
        """Flip a stranded EXECUTING row back to SUCCEEDED — the conditional
        UPDATE only fires when the row is still EXECUTING, so a concurrent
        stamp always wins."""
        result = await self.session.execute(
            update(Proposal)
            .where(
                col(Proposal.proposal_id) == proposal.proposal_id,
                col(Proposal.status) == ProposalStatus.EXECUTING,
            )
            .values(status=ProposalStatus.SUCCEEDED)
        )
        if getattr(result, "rowcount", None) == 0:
            await self.session.refresh(proposal)
            return
        proposal.status = ProposalStatus.SUCCEEDED
        self.session.add(
            ProposalExecutionLog(
                proposal_id=proposal.proposal_id,
                execution_step="recovery",
                status="completed",
                result={"source": "execution recovery sweep — no sealed or pending EXECUTE anywhere"},
            )
        )
        await self.session.commit()
        logger.warning("execution recovery released stranded EXECUTING proposal %s back to succeeded", proposal.proposal_id)

    async def expire_stale_proposals(self) -> int:
        """Mark ACTIVE proposals whose voting window has ended as EXPIRED (#1646).

        ``create_vote`` already refuses votes outside the window and tallies are
        frozen at ``voting_ends``, so this changes only the stored status — it
        does not touch any tally. ``close_proposal`` still accepts EXPIRED and
        resolves it to SUCCEEDED/DEFEATED, so an expired proposal is never
        stranded. Returns the number of proposals transitioned.
        """
        # naive-now like expire_stale_delegations: SQLite round-trips datetimes
        # naive, and the bulk UPDATE's session synchronization evaluates the
        # WHERE in Python against the rows the stamping SELECT just loaded —
        # an aware now would TypeError against them.
        now = datetime.now(UTC).replace(tzinfo=None)
        rows = (
            (
                await self.session.execute(
                    select(Proposal)
                    .where(col(Proposal.status) == ProposalStatus.ACTIVE)
                    .where(col(Proposal.voting_ends) < now)
                )
            )
            .scalars()
            .all()
        )
        # #5122: expiring a proposal is an observation past the wall-clock end of
        # its voting — the earliest regular one the service makes — so stamp the
        # timelock anchor in the same pass, best-effort per chain. The relabel
        # itself never waits on the chain: rows whose chain is unreachable expire
        # unstamped and the anchor waits for the next pass or the close/execute
        # self-heal. First writer wins; close_proposal may already have stamped.
        heights: dict[str, int] = {}
        for chain_id in {r.chain_id for r in rows if r.voting_ended_height is None}:
            try:
                heights[chain_id] = await self._blockchain.get_block_height(chain_id)
            except _OPS_ERRORS as e:
                logger.warning("expiry sweep could not read height on %s for anchor stamping: %s", chain_id, e)
        stamped = 0
        for row in rows:
            if row.voting_ended_height is None and row.chain_id in heights:
                row.voting_ended_height = heights[row.chain_id]
                stamped += 1
        stmt = (
            update(Proposal)
            .where(col(Proposal.status) == ProposalStatus.ACTIVE)
            .where(col(Proposal.voting_ends) < now)
            .values(status=ProposalStatus.EXPIRED)
        )
        result = await self.session.execute(stmt)
        await self.session.commit()
        if stamped:
            logger.info("expiry sweep stamped real voting-end heights on %s proposals", stamped)
        return cast(Any, result).rowcount or 0

    async def expire_stale_delegations(self) -> int:
        """Flip ``is_active`` off delegations past ``expires_at`` (#3894).

        ``_active_delegations`` already filters expired rows at read time,
        but the table is append-only — without a sweep, expired rows stay
        ``is_active=True`` forever and every power calculation keeps
        scanning them. ``expires_at`` is currently never set by the API,
        so this is dormant correctness until delegations gain a TTL.
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = (
            update(Delegation)
            .where(col(Delegation.is_active).is_(True))
            .where(col(Delegation.expires_at).is_not(None))
            .where(col(Delegation.expires_at) <= now)
            .values(is_active=False)
        )
        result = await self.session.execute(stmt)
        await self.session.commit()
        return cast(Any, result).rowcount or 0

    async def get_treasury(self) -> DaoTreasury | None:
        """Get DAO treasury"""
        stmt = select(DaoTreasury).where(DaoTreasury.treasury_id == "main_treasury")
        result = await self.session.execute(stmt)
        return result.scalars().first()

    _ANALYTICS_PERIODS = {
        "daily": timedelta(days=1),
        "weekly": timedelta(weeks=1),
        "monthly": timedelta(days=30),
        "yearly": timedelta(days=365),
    }

    async def get_analytics(self, period: str = "monthly") -> dict[str, Any]:
        """Get governance analytics for proposals created and votes cast in ``period``.

        Counts come from the ``proposals``/``votes`` tables — the previous
        hardcoded-zero stub reported fiction. ``all-time`` (and ``all``)
        lifts the window; any other unknown period raises ``ValueError``
        so the route can answer 400 instead of silently mis-scoping.
        """
        key = (period or "monthly").strip().lower()
        if key in ("all", "all-time", "all_time", "total"):
            since = None
        elif key in self._ANALYTICS_PERIODS:
            since = datetime.now(UTC) - self._ANALYTICS_PERIODS[key]
        else:
            raise ValueError(f"Unknown analytics period: {period}")

        proposal_filters = [col(Proposal.created_at) >= since] if since is not None else []
        vote_filters = [col(Vote.created_at) >= since] if since is not None else []

        async def _count(model: Any, filters: list[Any], extra: list[Any] | None = None) -> int:
            stmt = select(func.count()).select_from(model)
            for f in [*filters, *(extra or [])]:
                stmt = stmt.where(f)
            result = await self.session.execute(stmt)
            return int(result.scalar_one())

        return {
            "period": period,
            "total_proposals": await _count(Proposal, proposal_filters),
            "active_proposals": await _count(Proposal, proposal_filters, [col(Proposal.status) == ProposalStatus.ACTIVE]),
            "passed_proposals": await _count(
                Proposal,
                proposal_filters,
                [col(Proposal.status).in_([ProposalStatus.SUCCEEDED, ProposalStatus.EXECUTING, ProposalStatus.EXECUTED])],
            ),
            "total_votes": await _count(Vote, vote_filters),
        }

    async def update_proposal_status(self, proposal_id: str, status: str) -> Proposal | None:
        """Update proposal status.

        v0.7.4: When transitioning to ``succeeded``, emergency proposals must
        meet the 80% emergency quorum and 2/3 supermajority approval.
        """
        stmt = select(Proposal).where(Proposal.proposal_id == proposal_id)
        result = await self.session.execute(stmt)
        proposal = result.scalars().first()

        if proposal:
            # v0.7.4: Emergency proposal quorum enforcement on transition to succeeded
            if status == "succeeded" and proposal.proposal_type == "emergency":
                total_votes = proposal.yes_votes + proposal.no_votes + proposal.votes_abstain
                # #1647: same formula as close_proposal — abstentions count toward
                # quorum but not the approval denominator (yes / (yes + no)).
                decisive_votes = proposal.yes_votes + proposal.no_votes
                if total_votes > 0:
                    approval_rate = (proposal.yes_votes / decisive_votes) if decisive_votes > 0 else Decimal("0")
                    if approval_rate < settings.emergency_approval_percent / 100.0:
                        raise ValueError(
                            f"Emergency proposal approval {approval_rate:.1%} below "
                            f"required {settings.emergency_approval_percent:.1%} supermajority"
                        )
                    # Check quorum — emergency requires 80%
                    quorum_met = total_votes >= proposal.quorum_required
                    if not quorum_met:
                        raise ValueError(
                            f"Emergency proposal quorum not met: {total_votes} / {proposal.quorum_required} (80% required)"
                        )

            proposal.status = ProposalStatus(status)
            await self.session.commit()
            await self.session.refresh(proposal)

        return proposal

    def get_current_timestamp(self) -> int:
        """Get current Unix timestamp"""
        return int(time.time())

    # Token Staking Methods
    async def stake_tokens(self, staker_address: str, amount: Decimal, lock_period_days: int) -> TokenStake:
        """Stake tokens for enhanced voting power"""
        # #1644: amounts feed staked_tokens → voting power, and vote tallies.
        # A negative or zero amount is never legitimate — it would drive
        # voting power (and voting_power_used) negative and subtract from
        # proposal tallies.
        amount = Decimal(str(amount))
        if amount <= 0:
            raise ValueError(f"Stake amount must be positive, got {amount}")
        if lock_period_days < 1 or lock_period_days > self._MAX_LOCK_PERIOD_DAYS:
            raise ValueError(f"lock_period_days must be between 1 and {self._MAX_LOCK_PERIOD_DAYS}, got {lock_period_days}")

        token_record = await self._get_or_create_token_record(staker_address)

        # #2873: staked_tokens feeds voting power (balance + 2×staked) but the
        # credit was never backed — GovernanceToken.token_balance has no writer,
        # so the on-chain balance is the only balance of record. Refuse stakes
        # the wallet cannot back and fail closed when the chain cannot be
        # queried; otherwise any signer mints unlimited voting power.
        try:
            backing_units = await self._blockchain.get_voting_power(staker_address)
        except _OPS_ERRORS as e:
            raise ValueError(f"cannot verify on-chain balance for {staker_address}: {e}") from e
        # #3062: the chain reports raw compute units (UNITS_PER_AIT per AIT);
        # stakes are denominated in AIT — compare like with like or the cap
        # is off by 36,000,000× and never binds.
        backing = units_to_ait(Decimal(str(backing_units or 0)))
        # #3250: cap against the ACTIVE (unexpired) stake sum, not the
        # lifetime staked_tokens counter which is never decremented —
        # otherwise an address whose past stakes add up to its balance can
        # never stake again even after every lock has expired.
        active_staked = await self._active_staked_tokens(staker_address)
        if active_staked + amount > backing:
            raise ValueError(
                f"stake amount {amount} exceeds on-chain backing (active staked {active_staked}, balance {backing})"
            )

        stake = TokenStake(
            staker_address=staker_address,
            amount_staked=amount,
            lock_period_days=lock_period_days,
            staked_at=datetime.now(UTC).replace(tzinfo=None),
            unstakes_at=(datetime.now(UTC) + timedelta(days=lock_period_days)).replace(tzinfo=None),
            is_active=True,
        )
        self.session.add(stake)

        # Update governance token record
        token_record.staked_tokens += amount
        token_record.voting_power = await self.calculate_voting_power(staker_address)

        await self.session.commit()
        return stake

    async def unstake_tokens(self, staker_address: str, stake_id: str | None = None) -> list[TokenStake]:
        """Deactivate the staker's active stakes before their lock lapses (#4759).

        Service stakes are accounting records, not on-chain locks — flipping
        ``is_active`` drops the rows out of ``_active_staked_tokens`` (and
        therefore out of ``calculate_voting_power``) immediately, while votes
        already cast keep their snapshotted ``voting_power_used``. The
        ``staked_tokens`` lifetime counter is deliberately untouched — #3250
        documents it as never-decremented. ``stake_id`` scopes the unstake to
        one row; the staker filter makes another address's stake unreachable
        even when its id is known.
        """
        stmt = select(TokenStake).where(
            col(TokenStake.staker_address) == staker_address,
            col(TokenStake.is_active).is_(True),  # noqa: E712
        )
        if stake_id is not None:
            stmt = stmt.where(col(TokenStake.stake_id) == stake_id)
        result = await self.session.execute(stmt)
        stakes = list(result.scalars().all())
        if not stakes:
            target = f" {stake_id}" if stake_id else ""
            raise ValueError(f"no active stake{target} for {staker_address}")
        for stake in stakes:
            stake.is_active = False
        token_record = await self._get_token_record(staker_address)
        if token_record is not None:
            token_record.voting_power = await self.calculate_voting_power(staker_address)
        await self.session.commit()
        return stakes

    async def calculate_voting_power(self, address: str) -> Decimal:
        """Calculate total voting power for address — fails closed to zero
        when the backing check cannot run (chain or store unreadable)."""
        try:
            return await self._current_backed_power(address)
        except _OPS_ERRORS as e:
            logger.warning("voting power fails closed for %s: %s", address, e)
            return Decimal("0")

    async def _active_delegations(self, *, delegator: str | None = None, delegate: str | None = None) -> list[Delegation]:
        """Active delegation rows: ``is_active`` and not past ``expires_at``.

        Nothing ever set ``expires_at`` before #3252, but the column exists —
        honor it so an expiring delegation stops moving power on schedule.
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = select(Delegation).where(
            col(Delegation.is_active).is_(True),
            or_(col(Delegation.expires_at).is_(None), col(Delegation.expires_at) > now),
        )
        if delegator is not None:
            stmt = stmt.where(col(Delegation.delegator_address) == delegator)
        if delegate is not None:
            stmt = stmt.where(col(Delegation.delegate_address) == delegate)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def _own_backed_power(self, address: str, *, _cache: dict[tuple[str, str], Decimal] | None = None) -> Decimal:
        """The address's OWN stake-backed power — no delegation flows.

        This is the body ``_current_backed_power`` had before #3252 and the
        quantity delegation may draw on: received delegations cannot be
        re-delegated, so amplification chains cannot form.
        """
        key = ("own", address.lower())
        if _cache is not None and key in _cache:
            return _cache[key]
        token_record = await self._get_token_record(address)
        if not token_record:
            power = Decimal("0")
        else:
            base_power = Decimal(token_record.token_balance or 0)
            staked = await self._active_staked_tokens(address)
            if staked <= 0:
                power = base_power
            else:
                balance_units = await self._blockchain.get_voting_power(address)
                backed = min(staked, units_to_ait(Decimal(str(balance_units or 0))))
                # Formula: balance + (staked * 2)
                power = base_power + backed * 2
        if _cache is not None:
            _cache[key] = power
        return power

    async def _delegated_out_total(self, address: str, *, _cache: dict[tuple[str, str], Decimal] | None = None) -> Decimal:
        """Sum of the address's active outgoing delegation amounts (raw)."""
        key = ("out", address.lower())
        if _cache is not None and key in _cache:
            return _cache[key]
        rows = await self._active_delegations(delegator=address)
        total = sum((Decimal(d.voting_power or 0) for d in rows), Decimal("0"))
        if _cache is not None:
            _cache[key] = total
        return total

    async def _current_backed_power(self, address: str, *, _cache: dict[tuple[str, str], Decimal] | None = None) -> Decimal:
        """Effective voting power at this instant; raises ``_OPS_ERRORS``
        when the chain cannot be queried so each caller picks its failure mode.

        #3062: own power is stake-backed only — unexpired ``token_stakes``
        capped by the wallet's *current* on-chain balance. #3252: active
        ``delegations`` rows now actually move power:

        - outgoing: the delegator keeps ``own - delegated``; if the stored
          sum exceeds current backing (balance moved after delegating),
          outgoing is clamped proportionally so total delegated-out never
          exceeds the delegator's own power;
        - incoming: each delegation contributes ``amount * scale`` where
          ``scale = min(1, delegator_own / delegator_total_out)`` — the same
          proportional clamp applied from the receiving side, so a
          delegator's backing is split fairly across its delegates and can
          never be counted twice.

        Received delegations are NOT re-delegatable (delegation draws on
        ``_own_backed_power`` only), which keeps the flow acyclic.
        """
        own = await self._own_backed_power(address, _cache=_cache)
        out_total = await self._delegated_out_total(address, _cache=_cache)
        keep = max(Decimal("0"), own - min(out_total, own))

        incoming = Decimal("0")
        for d in await self._active_delegations(delegate=address):
            delegator = str(d.delegator_address or "")
            if not delegator:
                continue
            d_own = await self._own_backed_power(delegator, _cache=_cache)
            d_out = await self._delegated_out_total(delegator, _cache=_cache)
            if d_out <= 0:
                continue
            scale = min(Decimal("1"), d_own / d_out)
            incoming += Decimal(d.voting_power or 0) * scale
        power = keep + incoming
        if _cache is not None:
            _cache[("eff", address.lower())] = power
        return power

    async def _active_staked_tokens(self, address: str) -> Decimal:
        """Sum of the address's stake amounts whose lock has not expired.

        #3894: the ``unstakes_at`` predicate moved into SQL — the table is
        append-only, so the Python-side filter used to materialize every
        stake row the address ever created.
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        stmt = select(TokenStake).where(
            TokenStake.staker_address == address,
            TokenStake.is_active == True,  # noqa: E712
            or_(col(TokenStake.unstakes_at).is_(None), col(TokenStake.unstakes_at) > now),
        )
        result = await self.session.execute(stmt)
        return sum((Decimal(stake.amount_staked or 0) for stake in result.scalars().all()), Decimal("0"))

    async def _get_or_create_token_record(self, address: str) -> GovernanceToken:
        """Get or create governance token record for address"""
        token_record = await self._get_token_record(address)
        if not token_record:
            token_record = GovernanceToken(
                holder_address=address,
                token_balance=Decimal("0"),
                staked_tokens=Decimal("0"),
                voting_power=Decimal("0"),
            )
            self.session.add(token_record)
            await self.session.commit()
            await self.session.refresh(token_record)
        return token_record

    async def _get_token_record(self, address: str) -> GovernanceToken | None:
        """Get governance token record for address"""
        stmt = select(GovernanceToken).where(GovernanceToken.holder_address == address)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    # Delegation Methods
    async def delegate_voting_power(self, delegator_address: str, delegate_address: str, amount: Decimal) -> Delegation:
        """Delegate voting power to another address"""
        # #3252: the bound is the delegator's OWN backed power minus what it
        # already delegated out — received delegations are not re-delegatable
        # (that would let power amplify through chains), and the SUM over
        # active outgoing rows must stay within backing, not just each row.
        # The chain read fails closed: an unverifiable balance refuses the
        # delegation rather than storing an unbacked row.
        try:
            own_power = await self._own_backed_power(delegator_address)
        except _OPS_ERRORS as e:
            raise ValueError(f"cannot verify backing for {delegator_address}: {e}") from e
        amount_dec = Decimal(str(amount))
        # #1644: the power check only rejects amount > power — a zero or
        # negative amount slipped through and stored a meaningless (or
        # tally-subtracting) delegation row.
        if amount_dec <= 0:
            raise ValueError(f"Delegation amount must be positive, got {amount_dec}")
        already_out = await self._delegated_out_total(delegator_address)
        delegatable = max(Decimal("0"), own_power - already_out)
        if amount_dec > delegatable:
            raise ValueError(
                f"Insufficient own backing for delegation: own {own_power}, "
                f"already delegated {already_out}, requested {amount_dec}"
            )

        delegation = Delegation(
            delegator_address=delegator_address,
            delegate_address=delegate_address,
            voting_power=amount_dec,
            is_active=True,
        )
        self.session.add(delegation)
        await self.session.commit()
        return delegation
