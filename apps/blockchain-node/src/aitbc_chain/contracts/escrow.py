from __future__ import annotations

"""
Smart Contract Escrow System
Handles automated payment holding and release for AI job market
"""

import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ..base_models import Escrow

from sqlalchemy.exc import SQLAlchemyError

from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import units_to_ait

logger = get_logger(__name__)

# Narrowed failure surfaces for the DB/chain reads below (#1860): SQLAlchemyError
# covers session/driver failures; the builtins cover record-shape access and
# Decimal/int conversions. Anything outside propagates rather than silently
# reporting "no escrow".
_ESCROW_DB_ERRORS = (
    SQLAlchemyError,
    ArithmeticError,
    AttributeError,
    KeyError,
    OSError,
    TypeError,
    ValueError,
)


async def _aitbc_chain_session_scope():
    from ..database import session_scope

    return session_scope


def log_info(message: str) -> None:
    """Simple logging function"""
    logger.info(message)


def log_info_old(message: str) -> None:
    """Legacy logging function - use logger instead"""
    logger.info("[EscrowManager] %s", message)


def contract_id_for(buyer: str, provider: str, job_id: str) -> str:
    """Deterministic contract id for one (buyer, provider, job_id).

    The single id derivation: the same job must answer with the same
    contract_id from every RPC worker and every code path (#780). Any
    time-based or random input would fork the id per caller, which is how
    two --workers processes returned different ids for one job.
    """
    return "escrow_" + hashlib.sha256(f"{buyer}:{provider}:{job_id}".encode()).hexdigest()[:16]


class EscrowState(Enum):
    CREATED = "created"
    FUNDED = "funded"
    JOB_STARTED = "job_started"
    JOB_COMPLETED = "job_completed"
    DISPUTED = "disputed"
    RESOLVED = "resolved"
    RELEASED = "released"
    REFUNDED = "refunded"
    EXPIRED = "expired"


# States with no outgoing transition in this manager. JOB_COMPLETED is
# deliberately absent: it is the state release_payment settles from, not a
# terminal state. Terminal contracts are still cached briefly for settlement
# idempotency and status reads, but their number must stay bounded (#3821).
TERMINAL_ESCROW_STATES = frozenset({EscrowState.RESOLVED, EscrowState.RELEASED, EscrowState.REFUNDED, EscrowState.EXPIRED})
DEFAULT_TERMINAL_CACHE_LIMIT = 10_000


class DisputeReason(Enum):
    QUALITY_ISSUES = "quality_issues"
    DELIVERY_LATE = "delivery_late"
    INCOMPLETE_WORK = "incomplete_work"
    TECHNICAL_ISSUES = "technical_issues"
    PAYMENT_DISPUTE = "payment_dispute"
    OTHER = "other"


@dataclass
class EscrowContract:
    contract_id: str
    job_id: str
    client_address: str
    agent_address: str
    amount: Decimal
    fee_rate: Decimal
    created_at: float
    expires_at: float
    state: EscrowState
    milestones: list[dict[str, Any]]
    current_milestone: int
    dispute_reason: DisputeReason | None
    dispute_evidence: list[dict[str, Any]]
    resolution: dict[str, Any] | None
    released_amount: Decimal
    refunded_amount: Decimal
    # E1: protected fixed-duration GPU rental quote snapshot, frozen at funding.
    protected: bool = False
    energy_quote_snapshot: dict[str, Any] | None = None
    energy_quote_id: str | None = None
    energy_quote_digest: str | None = None
    energy_settlement_route: str | None = None
    energy_settlement_asset: str | None = None
    energy_settlement_unit_scale: int | None = None
    energy_net_floor_units: int | None = None
    energy_provider_credit_units: int | None = None
    energy_fee_basis_points: int | None = None
    # The ESCROW_LOCK transaction hash this contract was funded against. Set at
    # funding time from the hash the caller verified against the chain/mempool —
    # funding on an unverified hash is refused (ESC-FUND-1).
    lock_tx_hash: str | None = None


@dataclass
class Milestone:
    milestone_id: str
    description: str
    amount: Decimal
    completed: bool
    completed_at: float | None
    verified: bool


# The escrow contract's default_fee_rate (0.025) expressed in basis points —
# the rate a settlement used when the row carries no explicit
# energy_fee_basis_points.
DEFAULT_FEE_BPS = 250


def expected_release_units(
    billed_units: int,
    *,
    fee_bps: int,
    protected: bool,
    credit_units: int | None,
) -> int:
    """The release leg value the route signs, in whole compute-units (A7d).

    Integer math only — the sealed leg must equal what
    ``recompute_release_proofs`` derives from the recorded billed, so both
    sides share this one function and neither goes through the 28-digit
    Decimal AIT round-trip (which can cross an exact .5 rounding boundary).

        net      = max(1, round_half_up(B · (10000 − bps) / 10000))
        expected = max(net, credit_units)   # protected
    """
    net = int((Decimal(billed_units) * Decimal(10000 - fee_bps) / Decimal(10000)).to_integral_value(rounding=ROUND_HALF_UP))
    expected = max(net, 1)
    if protected and credit_units is not None:
        expected = max(expected, credit_units)
    return expected


# How long a contract rebuilt from its row stays open; the same ceiling a freshly
# created contract is capped at (EscrowManager.max_contract_duration).
MAX_CONTRACT_DURATION_SECONDS = 86400 * 30


def row_state_for(released_at: Any, refunded_at: Any) -> str:
    """The EscrowState value an escrow row reads as, from its settlement timestamps (#780).

    The mapping the migration backfill applies and readers fall back to while a row's
    ``state`` is still NULL: a settled row is RELEASED or REFUNDED, anything else is
    FUNDED, because the table only ever held funded locks.
    """
    if released_at is not None:
        return EscrowState.RELEASED.value
    if refunded_at is not None:
        return EscrowState.REFUNDED.value
    return EscrowState.FUNDED.value


def default_milestones(amount: Decimal, *, completed: bool = False) -> list[dict[str, Any]]:
    """The single "complete the job" milestone a contract without explicit ones carries."""
    return [{"milestone_id": "milestone_1", "description": "Complete job", "amount": amount, "completed": completed}]


def serialise_milestones(milestones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """JSON-safe copy of a contract's milestones: Decimal amounts become strings."""
    out: list[dict[str, Any]] = []
    for milestone in milestones:
        item = dict(milestone)
        if "amount" in item:
            item["amount"] = str(item["amount"])
        out.append(item)
    return out


def deserialise_milestones(raw: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Inverse of serialise_milestones: amounts back to Decimal."""
    out: list[dict[str, Any]] = []
    for milestone in raw or []:
        item = dict(milestone)
        if "amount" in item:
            item["amount"] = Decimal(str(item["amount"]))
        out.append(item)
    return out


def escrow_state_columns(
    *,
    buyer: str,
    provider: str,
    job_id: str,
    amount_units: int,
    created_at: datetime,
    protected: bool = False,
    energy_fee_basis_points: int | None = None,
    released_at: Any = None,
    refunded_at: Any = None,
) -> dict[str, Any]:
    """The #780 contract-state columns for a row built from chain facts alone.

    Used where there is no live contract to read them from: the reconstruction of a
    row from its on-chain lock. The migration backfill applies the same rules in plain
    SQL-side Python (migrations do not import application code), and a test holds the
    two together.
    """
    state = row_state_for(released_at, refunded_at)
    fee_bps = energy_fee_basis_points if protected and energy_fee_basis_points is not None else DEFAULT_FEE_BPS
    return {
        "contract_id": contract_id_for(buyer, provider, job_id),
        "state": state,
        "expires_at": created_at + timedelta(seconds=MAX_CONTRACT_DURATION_SECONDS),
        "fee_bps": fee_bps,
        "milestones": serialise_milestones(
            default_milestones(units_to_ait(amount_units), completed=state == EscrowState.RELEASED.value)
        ),
        "current_milestone": 0,
    }


def sealed_escrow_lock_from_chain(session: Any, job_id: str) -> Any | None:
    """The newest sealed, money-valid ESCROW_LOCK for one job in the local chain view."""
    from sqlmodel import select

    from ..base_models import Transaction

    lock_stmt = (
        select(Transaction)
        .where(Transaction.type == "ESCROW_LOCK")
        .where(Transaction.status == "confirmed")
        .where(Transaction.block_height.is_not(None))  # type: ignore[union-attr]
        .where(Transaction.payload["job_id"].as_string() == job_id)
        .order_by(Transaction.id.desc())  # type: ignore[union-attr]
    )
    return session.exec(lock_stmt).first()


def recompute_release_proofs(
    release_legs: list[dict[str, Any]],
    billed_legs: list[dict[str, Any]] | None,
    *,
    fee_bps: int,
    protected: bool,
    credit_units: int | None,
    net_floor_units: int | None = None,
    lock_units: int,
) -> tuple[int, int] | None:
    """Prove sealed release legs by recomputing the route's own fee rule (A7).

    The route signs ``V = max(ait_to_units(released_ait), 1)`` where
    ``released_ait = billed·(1−r)``, bumped to the signed provider credit for
    energy-protected escrows (E1). Given the billed gross the route recorded
    per submission (``billed_legs``, keyed by the submission's tx hash), every
    sealed release leg must match the recompute exactly:

        expected = max(1, round_half_up(B·(1−bps/10⁴)))            unprotected
        expected = max(net, credit_units)                          protected

    Pairing is strict on tx_hash: a sealed release leg without a recorded
    billed entry, or a billed entry that recomputes to a different sealed
    value, proves nothing — ``None``. Orphaned billed entries (a dropped
    re-drive's hash) are tolerated; they never sealed, so they cannot match.
    Multiple sealed release legs mean reused job ids / multiple contracts —
    which contract's protected fields applied is unknowable from the row, so
    that shape is unproven too. A protected billed below the credit or the
    net floor is refused as well — the route rejects that release outright
    (``billable < target`` / ``< floor`` → 422, no leg submitted), so an
    entry claiming it is corrupt, and letting it through would report a
    negative withheld. Returns ``(billed_total, withheld_total)`` — withheld
    being billed minus paid, the fee bound — or ``None``.
    """
    if not release_legs or len(release_legs) > 1:
        return None
    # #3946: an empty billed_legs column no longer fails closed by itself —
    # the per-leg fallback below proves from payload-carried gross when the
    # row write never landed. Legs predating the payload field still carry
    # neither and stay unproven exactly as before.
    if not billed_legs and not any(isinstance(leg.get("billed"), int) for leg in release_legs):
        return None
    # fee_bps == 0 is a legal signed quote (energy_pricing allows it): net
    # equals billed and nothing is withheld. Only negative and >= 100% are
    # not rates at all.
    if not (0 <= fee_bps < 10000):
        return None
    by_hash = {
        e.get("tx_hash"): e.get("billed")
        for e in billed_legs or []
        if isinstance(e, dict) and isinstance(e.get("tx_hash"), str)
    }
    billed_total = 0
    sealed_total = 0
    for leg in release_legs:
        matched = _match_release_leg(
            leg,
            by_hash,
            fee_bps=fee_bps,
            protected=protected,
            credit_units=credit_units,
            net_floor_units=net_floor_units,
            lock_units=lock_units,
        )
        if matched is None:
            return None
        billed_total += matched[0]
        sealed_total += matched[1]
    if billed_total - sealed_total < 0:
        return None
    return billed_total, billed_total - sealed_total


def _match_release_leg(
    leg: dict[str, Any],
    by_hash: dict[Any, Any],
    *,
    fee_bps: int,
    protected: bool,
    credit_units: int | None,
    net_floor_units: int | None,
    lock_units: int,
) -> tuple[int, int] | None:
    """Prove one sealed release leg against its billed gross — ``(billed, sealed)`` or ``None``."""
    tx_hash = leg.get("tx_hash")
    value = leg.get("value")
    billed = by_hash.get(tx_hash) if isinstance(tx_hash, str) else None
    # #3946: when the row-side entry is missing (the releasing node's write
    # never landed), the gross signed into the leg's own payload is the same
    # fact from chain truth. A row entry that disagrees with the chain is
    # proof of nothing either way — refuse rather than pick one.
    chain_billed = leg.get("billed")
    if isinstance(chain_billed, bool) or not isinstance(chain_billed, int):
        chain_billed = None
    if billed is None:
        billed = chain_billed
    elif chain_billed is not None and chain_billed != billed:
        return None
    if not isinstance(billed, int) or not isinstance(value, int):
        return None
    if billed <= 0 or billed > lock_units:
        return None
    if protected and (billed < (credit_units or 0) or billed < (net_floor_units or 0)):
        return None
    expected = expected_release_units(billed, fee_bps=fee_bps, protected=protected, credit_units=credit_units)
    if value != expected:
        return None
    return billed, value


def _accumulate_settlement_leg(legs: dict[str, Any], tx: Any) -> None:
    """Fold one chain settlement txn into the ``legs`` aggregate."""
    if tx.type == "ESCROW_LOCK":
        # The lock is custody context, not a settlement leg — it feeds
        # the fee-bound cap without affecting the "any settlement leg
        # exists" gate below.
        legs["locked_amount"] += tx.value or 0
        return
    # Floor gate (C18 F-A): every release/refund-TYPE leg feeds the
    # height floor regardless of its payload action — the pass's
    # type-based floor counts them all, so a pre-fork leg with an odd
    # or missing action can't slip the retry's gate. NULL height
    # fails closed.
    h = tx.block_height
    if h is None:
        legs["null_settlement_height"] = True
    elif legs["min_settlement_height"] is None or h < legs["min_settlement_height"]:
        legs["min_settlement_height"] = h
    action = (tx.payload or {}).get("action")
    if action == "escrow_release":
        legs["released_amount"] += tx.value or 0
        legs["release_values"].append(tx.value or 0)
        # #3946: the signed payload carries the billed gross this leg settles
        # (absent on pre-#3946 legs) — the proof can recompute from chain truth
        # even when the releasing node never wrote its row-side entry.
        billed = (tx.payload or {}).get("billed")
        leg: dict[str, Any] = {"tx_hash": tx.tx_hash, "value": tx.value or 0}
        if isinstance(billed, int) and not isinstance(billed, bool) and billed > 0:
            leg["billed"] = billed
        legs["release_legs"].append(leg)
        legs["release_tx_hash"] = tx.tx_hash
        legs["released_at"] = tx.created_at
    elif action == "escrow_refund":
        legs["refunded_amount"] += tx.value or 0
        legs["refund_values"].append(tx.value or 0)
        legs["refund_tx_hash"] = tx.tx_hash
        legs["refunded_at"] = tx.created_at


def settlement_legs_from_chain(session: Any, job_id: str) -> dict[str, Any] | None:
    """Aggregate a job's settled escrow legs from the canonical on-chain txns.

    A metered release settles two legs for one job -- the provider's payment and
    the buyer's unbilled change -- so the single most recent settlement txn cannot
    describe it. Reading only that one lets mining order decide the outcome: a
    release whose change happened to be mined last reads back as a refund, and
    either way the other leg is lost entirely.

    ``refunded_at`` is left unset whenever a release exists. It marks an escrow
    refunded *instead of* released, which is what the duplicate-release guard
    tests before ``released_at``; a release's change is carried by
    ``refunded_amount``/``refund_tx_hash`` instead.

    Returns ``None`` when this node's chain holds no settlement txn for the job,
    which is the ordinary case for an escrow that is still locked.
    """
    try:
        from sqlmodel import select

        from ..base_models import Transaction
    except ImportError as e:
        logger.warning("Could not import chain models for settlement lookup: %s", e)
        return None

    try:
        # #3156: only legs whose apply succeeded count — a failed leg
        # carries a block_height but moved no value, and a rejected leg is
        # a dead letter (tx_sealed_for_money's status half). Height stays
        # visible so a confirmed leg with NULL height still trips the
        # null_settlement_height fail-closed below.
        stmt = (
            select(Transaction)
            .where(Transaction.type.in_(("ESCROW_LOCK", "ESCROW_RELEASE", "ESCROW_REFUND")))  # type: ignore[attr-defined]
            .where(Transaction.status == "confirmed")
            .where(Transaction.payload["job_id"].as_string() == job_id)
            # #3502: only confirmed applies moved value — a rejected row
            # (apply-time refusal, e.g. the obligation bound) must not
            # inflate the settled sums the release delta and row
            # backfills derive from.
            .where(Transaction.status == "confirmed")
            .order_by(Transaction.id)  # type: ignore[arg-type]
        )
        legs: dict[str, Any] = {
            "locked_amount": 0,
            "released_amount": 0,
            "refunded_amount": 0,
            "release_values": [],
            "release_legs": [],
            "refund_values": [],
            "release_tx_hash": None,
            "refund_tx_hash": None,
            "released_at": None,
            "refunded_at": None,
            "min_settlement_height": None,
            "null_settlement_height": False,
        }
        for tx in session.exec(stmt):
            _accumulate_settlement_leg(legs, tx)
    except _ESCROW_DB_ERRORS as e:
        logger.warning("Failed to read settlement legs for job %s from chain: %s", job_id, e)
        return None

    if legs["release_tx_hash"] is None and legs["refund_tx_hash"] is None:
        return None
    if legs["release_tx_hash"] is not None:
        legs["status"] = "released"
        legs["refunded_at"] = None
    else:
        legs["status"] = "refunded"
        legs["released_at"] = None
    return legs


def backfill_settlement_legs(session: Any, record: Escrow) -> bool:
    """Fill a settled escrow row's per-leg amounts from the chain, in place.

    Only the node that serves a release writes the amounts, so a row rebuilt on
    any other node carries the settlement's status and timestamps but not what it
    moved. Rows written before metered settlement existed have no amounts either.
    Both then fall back to reporting the whole lock as the settled leg, which
    overstates every release by the platform fee and hides a metered release's
    change completely. The settlement txns are on this node's chain in both
    cases, so take the amounts from there and keep them.

    Returns True when the row was changed.
    """
    # Serialise with the release/refund routes (#831): same stripe flock,
    # then refresh — a settlement that landed after the caller's read is
    # only visible on fresh attributes. Busy/unavailable lock skips the
    # heal (fail closed); a fileless db runs ungated.
    from .escrow_txn import escrow_row_lock

    with escrow_row_lock(session, record.job_id) as locked:
        if not locked:
            return False
        session.refresh(record)
        if record.released_amount is not None or record.refunded_amount is not None:
            return False
        if record.released_at is None and record.refunded_at is None:
            return False
        legs = settlement_legs_from_chain(session, record.job_id)
        if legs is None:
            return False
        return _apply_backfilled_legs(session, record, legs)


def _apply_backfilled_legs(session: Any, record: Escrow, legs: dict[str, Any]) -> bool:
    record.released_amount = legs["released_amount"]
    # #3980: the legs sums initialise at 0 — a released row with no refund
    # leg must keep refunded_amount NULL (the "unmarked" shape the change
    # pass scans for), not adopt the empty sum as a real mark.
    record.refunded_amount = legs["refunded_amount"] if legs["refund_tx_hash"] else None
    if not record.release_tx_hash and legs["release_tx_hash"]:
        record.release_tx_hash = legs["release_tx_hash"]
    if not record.refund_tx_hash and legs["refund_tx_hash"]:
        record.refund_tx_hash = legs["refund_tx_hash"]
    if legs["status"] == "released" and record.refunded_at is not None:
        # The row was rebuilt from the change leg alone, so a release reads back
        # as a refund -- and the duplicate-release guard would 409 on it.
        record.status = "released"
        record.released_at = legs["released_at"]
        record.refunded_at = None
        record.state = row_state_for(record.released_at, record.refunded_at)
    session.add(record)
    session.commit()
    logger.info(
        "Back-filled settlement legs for job %s from chain: released=%s refunded=%s",
        record.job_id,
        legs["released_amount"],
        legs["refunded_amount"],
    )
    return True


def promote_settled_row_from_chain(session: Any, record: Escrow) -> bool:
    """Promote a still-non-terminal escrow row whose settlement sealed on-chain.

    Only the node that serves a release/refund writes the settlement columns;
    every other node keeps the row state it was built with. A follower that
    created or reconstructed the row while the escrow was still locked
    therefore reports ``locked``/``funded`` forever, even though the
    ESCROW_RELEASE/ESCROW_REFUND txns are sealed on the shared chain.
    ``settlement_legs_from_chain`` already derives the terminal state from
    those canonical txns, so promote the row when they exist — the read path
    then agrees on every host without shipping bookkeeping through consensus.

    Returns True when the row was changed.
    """
    from .escrow_txn import escrow_row_lock

    with escrow_row_lock(session, record.job_id) as locked:
        if not locked:
            return False
        session.refresh(record)
        if record.released_at is not None or record.refunded_at is not None:
            # Already terminal locally; amounts are backfill's job.
            return False
        legs = settlement_legs_from_chain(session, record.job_id)
        if legs is None:
            return False
        record.status = legs["status"]
        record.released_at = legs["released_at"]
        record.refunded_at = legs["refunded_at"]
        record.state = row_state_for(record.released_at, record.refunded_at)
        record.released_amount = legs["released_amount"]
        record.refunded_amount = legs["refunded_amount"]
        if legs["release_tx_hash"]:
            record.release_tx_hash = legs["release_tx_hash"]
        if legs["refund_tx_hash"]:
            record.refund_tx_hash = legs["refund_tx_hash"]
        session.add(record)
        session.commit()
        logger.info(
            "Promoted escrow row for job %s to %s from chain settlement legs",
            record.job_id,
            record.status,
        )
        return True


class EscrowManager:
    """Manages escrow contracts for AI job market"""

    def __init__(self, terminal_cache_limit: int = DEFAULT_TERMINAL_CACHE_LIMIT) -> None:
        if terminal_cache_limit < 1:
            raise ValueError("terminal_cache_limit must be at least 1")
        self.escrow_contracts: dict[str, EscrowContract] = {}
        self.active_contracts: set[str] = set()
        self.disputed_contracts: set[str] = set()
        # Terminal entries are useful for a short while: refund/release retries
        # and status reads consult them. Without a bound they nevertheless pin
        # every quote snapshot, milestone and evidence object for the process
        # lifetime. This order indexes only terminal entries; active contracts
        # are not evicted by it (#3821).
        self.terminal_cache_limit = terminal_cache_limit
        self._terminal_cache_order: OrderedDict[str, None] = OrderedDict()
        self.default_fee_rate = Decimal("0.025")
        self.max_contract_duration = MAX_CONTRACT_DURATION_SECONDS
        self.dispute_timeout = 86400 * 7
        self.min_dispute_evidence = 1
        self.max_dispute_evidence = 10
        self.min_milestone_amount = Decimal("0.01")
        self.max_milestones = 10
        self.verification_timeout = 86400

    def _track_terminal_cache_entry(self, contract_id: str, contract: EscrowContract) -> None:
        """Track a terminal cached contract and evict the least-recently-read overflow.

        ``escrow_contracts`` deliberately remains a plain dict: active escrows are
        working state, not cache overflow candidates. Terminal entries are the
        bounded read-through cache. The state machine mutates existing objects,
        so every transition into a terminal state must pass through here; reads
        can pass through ``note_contract_read`` to refresh recency.
        """
        if contract.state not in TERMINAL_ESCROW_STATES:
            self._terminal_cache_order.pop(contract_id, None)
            return
        if contract_id in self._terminal_cache_order:
            self._terminal_cache_order.move_to_end(contract_id)
        else:
            self._terminal_cache_order[contract_id] = None
        while len(self._terminal_cache_order) > self.terminal_cache_limit:
            evict_id, _ = self._terminal_cache_order.popitem(last=False)
            cached = self.escrow_contracts.get(evict_id)
            # The refund retry path can reset a residue-marked REFUNDED object to
            # FUNDED without rebuilding it. Such an id may still be in the order;
            # it is stale ordering metadata, never a reason to evict active state.
            if cached is None or cached.state not in TERMINAL_ESCROW_STATES:
                continue
            self.escrow_contracts.pop(evict_id, None)
            self.active_contracts.discard(evict_id)
            self.disputed_contracts.discard(evict_id)
            log_info(f"Evicted terminal contract from the bounded cache: {evict_id}")

    def note_contract_read(self, contract_id: str) -> None:
        """Refresh terminal-cache recency for a contract read by contract id."""
        contract = self.escrow_contracts.get(contract_id)
        if contract is not None:
            self._track_terminal_cache_entry(contract_id, contract)

    async def create_contract(
        self,
        job_id: str,
        client_address: str,
        agent_address: str,
        amount: Decimal,
        fee_rate: Decimal | None = None,
        milestones: list[dict[str, Any]] | None = None,
        duration_days: int = 30,
        *,
        protected: bool = False,
        energy_quote_snapshot: dict[str, Any] | None = None,
        energy_quote_id: str | None = None,
        energy_quote_digest: str | None = None,
        energy_settlement_route: str | None = None,
        energy_settlement_asset: str | None = None,
        energy_settlement_unit_scale: int | None = None,
        energy_net_floor_units: int | None = None,
        energy_provider_credit_units: int | None = None,
        energy_fee_basis_points: int | None = None,
    ) -> tuple[bool, str, str | None]:
        """Create new escrow contract"""
        try:
            if not self._validate_contract_inputs(job_id, client_address, agent_address, amount):
                return (False, "Invalid contract inputs", None)
            if protected and energy_fee_basis_points is not None:
                fee_rate = Decimal(energy_fee_basis_points) / Decimal(10000)
            fee_rate = fee_rate or self.default_fee_rate
            validated_milestones: list[dict[Any, Any]] = []
            if milestones:
                validated = await self._validate_milestones(milestones, amount)
                if not validated:
                    return (False, "Invalid milestones configuration", None)
                validated_milestones = validated
            else:
                validated_milestones = [
                    {"milestone_id": "milestone_1", "description": "Complete job", "amount": amount, "completed": False}
                ]
            contract_id = self._generate_contract_id(client_address, agent_address, job_id)
            current_time = time.time()
            contract = EscrowContract(
                contract_id=contract_id,
                job_id=job_id,
                client_address=client_address,
                agent_address=agent_address,
                # The escrowed principal, which is exactly what the buyer's
                # ESCROW_LOCK moved into the node wallet. This used to be the
                # amount plus the platform fee on top, a fee no one ever locked:
                # the fee is taken *out* of the escrow on release, where the
                # agent is paid the billed amount less ``fee_rate``. Carrying an
                # inflated principal made every refund pay out lock x 1.025 and
                # leak the fee out of the node wallet, since ``refund_contract``
                # and friends return ``amount - released_amount``. The milestones
                # below, ``load_from_db`` and ``_validate_milestones`` have always
                # treated this field as the plain principal.
                amount=amount,
                fee_rate=fee_rate,
                created_at=current_time,
                expires_at=current_time + duration_days * 86400,
                state=EscrowState.CREATED,
                milestones=validated_milestones,
                current_milestone=0,
                dispute_reason=None,
                dispute_evidence=[],
                resolution=None,
                released_amount=Decimal("0"),
                refunded_amount=Decimal("0"),
                protected=protected,
                energy_quote_snapshot=energy_quote_snapshot,
                energy_quote_id=energy_quote_id,
                energy_quote_digest=energy_quote_digest,
                energy_settlement_route=energy_settlement_route,
                energy_settlement_asset=energy_settlement_asset,
                energy_settlement_unit_scale=energy_settlement_unit_scale,
                energy_net_floor_units=energy_net_floor_units,
                energy_provider_credit_units=energy_provider_credit_units,
                energy_fee_basis_points=energy_fee_basis_points,
            )
            self.escrow_contracts[contract_id] = contract
            self._track_terminal_cache_entry(contract_id, contract)
            log_info(f"Escrow contract created: {contract_id} for job {job_id}")
            return (True, "Contract created successfully", contract_id)
        # contract boundary reports failure to caller
        except Exception as e:  # noqa: BLE001
            return (False, f"Contract creation failed: {str(e)}", None)

    def _validate_contract_inputs(self, job_id: str, client_address: str, agent_address: str, amount: Decimal) -> bool:
        """Validate contract creation inputs"""
        if not all([job_id, client_address, agent_address]):
            return False

        def _valid_addr(addr: str) -> bool:
            return addr.startswith("0x") and len(addr) == 42

        if not _valid_addr(client_address):
            return False
        if not _valid_addr(agent_address):
            return False
        if amount < 0:
            return False
        for contract in self.escrow_contracts.values():
            if contract.job_id == job_id:
                return False
        return True

    async def load_from_db(self) -> None:
        """Load active escrow records from the chain DB into memory."""
        try:
            from ..database import session_scope
            from ..base_models import Escrow as EscrowRecord
        except ImportError as e:
            logger.warning("Could not import DB for escrow loading: %s", e)
            return
        try:
            from sqlmodel import select

            with session_scope() as session:
                records = session.exec(
                    select(EscrowRecord).where(
                        EscrowRecord.released_at.is_(None),  # type: ignore[union-attr]
                        EscrowRecord.refunded_at.is_(None),  # type: ignore[union-attr]
                    )
                ).all()
                for record in records:
                    contract_id = contract_id_for(record.buyer, record.provider, record.job_id)
                    if contract_id in self.escrow_contracts:
                        continue
                    amount = units_to_ait(record.amount)
                    fee_rate = self.default_fee_rate
                    if record.protected and record.energy_fee_basis_points is not None:
                        fee_rate = Decimal(record.energy_fee_basis_points) / Decimal(10000)
                    contract = EscrowContract(
                        contract_id=contract_id,
                        job_id=record.job_id,
                        client_address=record.buyer,
                        agent_address=record.provider,
                        amount=amount,
                        fee_rate=fee_rate,
                        created_at=record.created_at.timestamp(),
                        expires_at=record.created_at.timestamp() + self.max_contract_duration,
                        state=EscrowState.FUNDED,
                        milestones=[
                            {
                                "milestone_id": "milestone_1",
                                "description": "Complete job",
                                "amount": amount,
                                "completed": False,
                            }
                        ],
                        current_milestone=0,
                        dispute_reason=None,
                        dispute_evidence=[],
                        resolution=None,
                        released_amount=Decimal("0"),
                        refunded_amount=Decimal("0"),
                        protected=record.protected,
                        energy_quote_snapshot=record.energy_quote_snapshot,
                        energy_quote_id=record.energy_quote_id,
                        energy_quote_digest=record.energy_quote_digest,
                        energy_settlement_route=record.energy_settlement_route,
                        energy_settlement_asset=record.energy_settlement_asset,
                        energy_settlement_unit_scale=record.energy_settlement_unit_scale,
                        energy_net_floor_units=record.energy_net_floor_units,
                        energy_provider_credit_units=record.energy_provider_credit_units,
                        energy_fee_basis_points=record.energy_fee_basis_points,
                        lock_tx_hash=record.lock_tx_hash,
                    )
                    self.escrow_contracts[contract_id] = contract
                    self._track_terminal_cache_entry(contract_id, contract)
                    self.active_contracts.add(contract_id)
                    logger.info("Loaded escrow contract %s for job %s from DB", contract_id, record.job_id)
        except _ESCROW_DB_ERRORS as e:
            logger.warning("Failed to load escrow contracts from DB: %s", e)

    async def reconstruct_escrow_row_from_chain(self, job_id: str) -> Escrow | None:
        """Force the row-level chain reconstruction even when a contract is cached.

        ``get_or_load_contract`` correctly prefers the cached contract, but a
        create whose row write failed leaves exactly that state: a live cache
        entry and no row. Recovery paths use this method when the row itself —
        not merely the contract cache — is the thing being repaired.
        """
        try:
            from ..database import session_scope
            from ..base_models import Escrow as EscrowRecord
        except ImportError as e:
            logger.warning("Could not import DB for escrow row reconstruction: %s", e)
            return None
        try:
            with session_scope() as session:
                record = session.get(EscrowRecord, job_id)
                if record is None:
                    record = await self._reconstruct_escrow_from_chain(session, job_id)
                if record is not None:
                    # sync Session, runs in a worker thread
                    session.refresh(record)  # ratchet: unawaited-async
                    session.expunge(record)
                return record
        except _ESCROW_DB_ERRORS as e:
            logger.warning("Failed to reconstruct escrow row for job %s: %s", job_id, e)
            return None

    async def _reconstruct_escrow_from_chain(self, session, job_id: str) -> Escrow | None:
        """Rebuild an Escrow DB record from on-chain ESCROW_LOCK/RELEASE/REFUND txns.

        commit 574ac00d5 fixed a session.get bug that prevented rows from being written,
        but existing lock transactions were never back-filled. This creates the missing
        Escrow record (and the in-memory contract) from the canonical on-chain state.
        """
        try:
            from ..base_models import Escrow
            from aitbc.crypto.signature_recovery import canonical_address
        except ImportError as e:
            logger.warning("Could not import chain models for escrow reconstruction: %s", e)
            return None

        try:
            # #3156: a failed/rejected lock moved no funds — it must not
            # reconstruct a funded row (tx_sealed_for_money predicate).
            lock_tx = sealed_escrow_lock_from_chain(session, job_id)
            if not lock_tx:
                return None
            payload = lock_tx.payload or {}
            if payload.get("action") != "escrow_lock" or payload.get("job_id") != job_id:
                return None

            buyer = payload.get("buyer") or lock_tx.sender
            provider = payload.get("provider")
            if not buyer or not provider:
                return None
            try:
                buyer = canonical_address(buyer)
                provider = canonical_address(provider)
            except (AttributeError, TypeError, ValueError):
                logger.warning("Could not canonicalise addresses for job %s lock tx", job_id)
                return None

            # Both settlement legs, not just the most recent txn: a metered
            # release pays the provider and returns the buyer's change as two
            # separate txns for one job, and taking the later of the two would
            # drop the other and let mining order decide the escrow's status.
            legs = settlement_legs_from_chain(session, job_id) or {}
            record_status = legs.get("status", "locked")

            # v0.25.5: accounts are created deterministically when the
            # ESCROW_LOCK/RELEASE/REFUND transaction is applied; do not
            # create them directly here.
            chain_id = lock_tx.chain_id

            energy_quote_id_raw = payload.get("energy_quote_id")
            energy_quote_digest_raw = payload.get("energy_quote_digest")
            # Fail closed on either marker: a malformed protected lock is still
            # protected, even when one of the two payload fields is unusable.
            energy_protected = bool(energy_quote_id_raw or energy_quote_digest_raw)
            energy_unit_scale_raw = payload.get("settlement_unit_scale")
            energy_unit_scale = (
                energy_unit_scale_raw
                if isinstance(energy_unit_scale_raw, int) and not isinstance(energy_unit_scale_raw, bool)
                else None
            )
            state_columns = escrow_state_columns(
                buyer=buyer,
                provider=provider,
                job_id=job_id,
                amount_units=lock_tx.value,
                created_at=lock_tx.created_at,
                protected=energy_protected,
                released_at=legs.get("released_at"),
                refunded_at=legs.get("refunded_at"),
            )
            if energy_protected:
                # The lock carries the quote id/digest, not the signed terms.
                # NULL is the truthful lifecycle fee while those terms are missing;
                # writing the 250 bps default would record a rate nobody signed.
                state_columns["fee_bps"] = None
            record = Escrow(
                job_id=job_id,
                chain_id=chain_id,
                buyer=buyer,
                provider=provider,
                amount=lock_tx.value,
                status=record_status,
                created_at=lock_tx.created_at,
                lock_tx_hash=lock_tx.tx_hash,
                released_at=legs.get("released_at"),
                refunded_at=legs.get("refunded_at"),
                released_amount=legs.get("released_amount"),
                # #3980: no refund leg → NULL, not the zero-initialised sum.
                refunded_amount=(legs.get("refunded_amount") if legs.get("refund_tx_hash") else None),
                # ``job_tx_hash`` is the software_job proof of work, not the
                # settlement; the release hash belongs in its own column.
                release_tx_hash=legs.get("release_tx_hash"),
                refund_tx_hash=legs.get("refund_tx_hash"),
                protected=energy_protected,
                energy_quote_id=energy_quote_id_raw if isinstance(energy_quote_id_raw, str) else None,
                energy_quote_digest=energy_quote_digest_raw if isinstance(energy_quote_digest_raw, str) else None,
                energy_settlement_route=(
                    payload.get("settlement_route") if isinstance(payload.get("settlement_route"), str) else None
                ),
                energy_settlement_asset=(
                    payload.get("settlement_asset") if isinstance(payload.get("settlement_asset"), str) else None
                ),
                energy_settlement_unit_scale=energy_unit_scale,
                **state_columns,
            )
            session.add(record)
            # sync Session, runs in a worker thread
            session.commit()  # ratchet: unawaited-async
            logger.info("Reconstructed escrow record for job %s from lock tx %s", job_id, lock_tx.tx_hash)
            return record
        except _ESCROW_DB_ERRORS as e:
            logger.warning("Failed to reconstruct escrow for job %s from chain: %s", job_id, e)
            return None

    def _cache_contract_from_record(self, record: Any) -> EscrowContract:
        """Build an EscrowContract from an escrow row and store it in the caches."""
        contract_id = contract_id_for(record.buyer, record.provider, record.job_id)
        amount = units_to_ait(record.amount)
        state = EscrowState.FUNDED
        if record.released_at:
            state = EscrowState.RELEASED
        elif record.refunded_at:
            state = EscrowState.REFUNDED
        fee_rate = self.default_fee_rate
        if record.protected and record.energy_fee_basis_points is not None:
            fee_rate = Decimal(record.energy_fee_basis_points) / Decimal(10000)
        contract = EscrowContract(
            contract_id=contract_id,
            job_id=record.job_id,
            client_address=record.buyer,
            agent_address=record.provider,
            amount=amount,
            fee_rate=fee_rate,
            created_at=record.created_at.timestamp(),
            expires_at=record.created_at.timestamp() + self.max_contract_duration,
            state=state,
            milestones=[
                {
                    "milestone_id": "milestone_1",
                    "description": "Complete job",
                    "amount": amount,
                    "completed": state == EscrowState.RELEASED,
                }
            ],
            current_milestone=0,
            dispute_reason=None,
            dispute_evidence=[],
            resolution=None,
            released_amount=(
                units_to_ait(record.released_amount)
                if record.released_amount is not None
                else (amount if record.released_at is not None else Decimal("0"))
            ),
            refunded_amount=(
                units_to_ait(record.refunded_amount)
                if record.refunded_amount is not None
                else (amount if record.refunded_at is not None else Decimal("0"))
            ),
            protected=record.protected,
            energy_quote_snapshot=record.energy_quote_snapshot,
            energy_quote_id=record.energy_quote_id,
            energy_quote_digest=record.energy_quote_digest,
            energy_settlement_route=record.energy_settlement_route,
            energy_settlement_asset=record.energy_settlement_asset,
            energy_settlement_unit_scale=record.energy_settlement_unit_scale,
            energy_net_floor_units=record.energy_net_floor_units,
            energy_provider_credit_units=record.energy_provider_credit_units,
            energy_fee_basis_points=record.energy_fee_basis_points,
            lock_tx_hash=record.lock_tx_hash,
        )
        self.escrow_contracts[contract_id] = contract
        self._track_terminal_cache_entry(contract_id, contract)
        if state not in TERMINAL_ESCROW_STATES:
            self.active_contracts.add(contract_id)
        return contract

    async def get_or_load_contract(self, job_id: str) -> EscrowContract | None:
        """Find a contract by job_id, loading from DB if not in memory."""
        for contract in self.escrow_contracts.values():
            if contract.job_id == job_id:
                self.note_contract_read(contract.contract_id)
                return contract
        try:
            from ..database import session_scope
            from ..base_models import Escrow as EscrowRecord
        except ImportError as e:
            logger.warning("Could not import DB for escrow lookup: %s", e)
            return None
        try:
            with session_scope() as session:
                record = session.get(EscrowRecord, job_id)
                if not record:
                    record = await self._reconstruct_escrow_from_chain(session, job_id)
                if not record:
                    return None
                return self._cache_contract_from_record(record)
        except _ESCROW_DB_ERRORS as e:
            logger.warning("Failed to load escrow contract for job %s: %s", job_id, e)
        return None

    async def _validate_milestones(
        self, milestones: list[dict[str, Any]], total_amount: Decimal
    ) -> list[dict[str, Any]] | None:
        """Validate milestone configuration"""
        if not milestones or len(milestones) > self.max_milestones:
            return None
        validated_milestones = []
        milestone_total = Decimal("0")
        for _i, milestone_data in enumerate(milestones):
            required_fields = ["milestone_id", "description", "amount"]
            if not all(field in milestone_data for field in required_fields):
                return None
            amount = Decimal(str(milestone_data["amount"]))
            if amount < self.min_milestone_amount:
                return None
            milestone_total += amount
            validated_milestones.append(
                {
                    "milestone_id": milestone_data["milestone_id"],
                    "description": milestone_data["description"],
                    "amount": amount,
                    "completed": False,
                    "verified": False,
                }
            )
        if abs(milestone_total - total_amount) > Decimal("0.01"):
            return None
        return validated_milestones

    def _generate_contract_id(self, client_address: str, agent_address: str, job_id: str) -> str:
        """Deterministic contract id — see contract_id_for (#780)."""
        return contract_id_for(client_address, agent_address, job_id)

    async def fund_contract(self, contract_id: str, payment_tx_hash: str, verified_lock: dict[str, Any]) -> tuple[bool, str]:
        """Fund escrow contract against a caller-verified ESCROW_LOCK.

        ``verified_lock`` is the lock transaction the route already loaded and
        field-checked (``escrow_routes._verify_funding_lock`` — sealed row or
        mempool entry). Its hash must equal ``payment_tx_hash``: funding an
        unverified or mismatched hash leaves the contract CREATED — a lock
        evicted from the mempool must not still mark the job funded
        (ESC-FUND-1).
        """
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state != EscrowState.CREATED:
            return (False, f"Cannot fund contract in {contract.state.value} state")
        observed = str(verified_lock.get("tx_hash") or verified_lock.get("hash") or "")
        if observed != payment_tx_hash:
            return (False, "Verified ESCROW_LOCK does not match payment_tx_hash")
        contract.state = EscrowState.FUNDED
        contract.lock_tx_hash = payment_tx_hash
        self.active_contracts.add(contract_id)
        log_info(f"Contract funded: {contract_id} (lock {payment_tx_hash})")
        return (True, "Contract funded successfully")

    async def start_job(self, contract_id: str) -> tuple[bool, str]:
        """Mark job as started"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state != EscrowState.FUNDED:
            return (False, f"Cannot start job in {contract.state.value} state")
        contract.state = EscrowState.JOB_STARTED
        log_info(f"Job started for contract: {contract_id}")
        return (True, "Job started successfully")

    async def complete_milestone(
        self, contract_id: str, milestone_id: str, evidence: dict[Any, Any] | None = None
    ) -> tuple[bool, str]:
        """Mark milestone as completed"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED, EscrowState.JOB_COMPLETED]:
            return (False, f"Cannot complete milestone in {contract.state.value} state")
        milestone = None
        for ms in contract.milestones:
            if ms["milestone_id"] == milestone_id:
                milestone = ms
                break
        if not milestone:
            return (False, "Milestone not found")
        if milestone["completed"]:
            return (False, "Milestone already completed")
        milestone["completed"] = True
        milestone["completed_at"] = time.time()
        if evidence:
            milestone["evidence"] = evidence
        if len(contract.milestones) > 1:
            all_completed = all(ms["completed"] for ms in contract.milestones)
            if all_completed:
                contract.state = EscrowState.JOB_COMPLETED
        log_info(f"Milestone {milestone_id} completed for contract: {contract_id}")
        return (True, "Milestone completed successfully")

    async def verify_milestone(self, contract_id: str, milestone_id: str) -> tuple[bool, str]:
        """Verify a completed milestone and release its payment."""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        milestone = None
        for ms in contract.milestones:
            if ms["milestone_id"] == milestone_id:
                milestone = ms
                break
        if not milestone:
            return (False, "Milestone not found")
        if not milestone["completed"]:
            return (False, "Milestone not completed")
        if milestone.get("verified", False):
            return (False, "Milestone already verified")
        milestone["verified"] = True
        await self._release_milestone_payment(contract_id, milestone_id)
        log_info(f"Milestone {milestone_id} verified for contract: {contract_id}")
        return (True, "Milestone verified successfully")

    async def _release_milestone_payment(self, contract_id: str, milestone_id: str) -> None:
        """Release payment for verified milestone"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return
        milestone = None
        for ms in contract.milestones:
            if ms["milestone_id"] == milestone_id:
                milestone = ms
                break
        if not milestone:
            return
        milestone_amount = Decimal(str(milestone["amount"]))
        platform_fee = milestone_amount * contract.fee_rate
        payment_amount = milestone_amount - platform_fee
        contract.released_amount += payment_amount
        log_info(f"Released {payment_amount} for milestone {milestone_id} in contract {contract_id}")

    def _enforce_energy_floor(self, contract: EscrowContract, billable: Decimal) -> tuple[bool, str] | None:
        """E1 floor check for protected escrows; returns the error result or None."""
        if contract.protected and contract.energy_provider_credit_units is not None:
            target_ait = units_to_ait(contract.energy_provider_credit_units)
            if billable < target_ait:
                return (False, "Protected escrow release would underpay the energy floor")
            if contract.energy_net_floor_units is not None:
                floor_ait = units_to_ait(contract.energy_net_floor_units)
                if billable < floor_ait:
                    return (False, "Protected escrow release would underpay the energy floor")
            if contract.released_amount < target_ait:
                contract.released_amount = target_ait
        return None

    async def release_payment(self, contract_id: str, billed_amount: Decimal | None = None) -> tuple[bool, str]:
        """Release payment to the agent, billing at most the escrowed amount.

        ``billed_amount`` is the gross amount the job actually consumed; the agent is
        paid that less the platform fee. Metered services lock an upper bound and bill
        real usage, so whatever is left unbilled is the caller's to return to the client
        -- this manager only tracks what was paid out. ``None`` bills the whole escrow,
        which is what a fixed-price job does. An amount above the escrow is clamped to
        it: the lock is the ceiling the client agreed to, and a job that overruns its
        estimate must not be able to charge past it.
        """
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state != EscrowState.JOB_COMPLETED:
            return (False, f"Cannot release payment in {contract.state.value} state")
        all_verified = all(ms.get("verified", False) for ms in contract.milestones)
        if not all_verified:
            return (False, "Not all milestones are verified")
        total_milestone_amount = Decimal(sum(Decimal(str(ms["amount"])) for ms in contract.milestones))
        billable: Decimal
        if billed_amount is None:
            billable = total_milestone_amount
        elif billed_amount <= 0:
            return (False, "Release amount must be positive")
        else:
            billable = Decimal(min(billed_amount, total_milestone_amount))
        platform_fee_total = billable * contract.fee_rate
        remaining_payment = billable - contract.released_amount - platform_fee_total
        if remaining_payment > 0:
            contract.released_amount += remaining_payment

        # E1: fixed-duration GPU rentals must pay the provider at least the frozen
        # energy floor. The locked gross must cover the signed provider credit,
        # otherwise the escrow is under-funded and cannot be released.
        floor_error = self._enforce_energy_floor(contract, billable)
        if floor_error is not None:
            return floor_error

        contract.state = EscrowState.RELEASED
        self.active_contracts.discard(contract_id)
        self._track_terminal_cache_entry(contract_id, contract)
        log_info(f"Payment released for contract: {contract_id} - billed {billable} of {total_milestone_amount}")
        return (True, "Payment released successfully")

    async def release_full_payment(self, contract_id: str) -> tuple[bool, str]:
        """Release the whole escrowed payment to the agent."""
        return await self.release_payment(contract_id)

    def evict_contract(self, contract_id: str) -> bool:
        """Forget the cached contract, so the next lookup rebuilds it from the escrow row.

        ``escrow_contracts`` is this worker's read-through cache of what the row and the
        chain say, not the record. A release or refund is applied in memory before it
        settles on-chain, so one that never lands must not leave this worker holding a
        contract that reads RELEASED or REFUNDED. The route's database transaction rolls
        the row back on its own; dropping the cached object makes the cache follow it, and
        ``get_or_load_contract`` rebuilds the contract from the row the way any other
        worker already does. Returns whether there was anything to forget.
        """
        known = contract_id in self.escrow_contracts
        self.escrow_contracts.pop(contract_id, None)
        self.active_contracts.discard(contract_id)
        self.disputed_contracts.discard(contract_id)
        self._terminal_cache_order.pop(contract_id, None)
        if known:
            log_info(f"Evicted unsettled contract from the cache: {contract_id}")
        return known

    async def create_dispute(
        self, contract_id: str, reason: DisputeReason, description: str, evidence: list[dict[str, Any]] | None = None
    ) -> tuple[bool, str]:
        """Create dispute for contract"""
        return await self._create_dispute(contract_id, reason, description, evidence)

    async def _create_dispute(
        self, contract_id: str, reason: DisputeReason, description: str, evidence: list[dict[str, Any]] | None = None
    ) -> tuple[bool, str]:
        """Internal dispute creation method"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state == EscrowState.DISPUTED:
            return (False, "Contract already disputed")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED, EscrowState.JOB_COMPLETED]:
            return (False, f"Cannot dispute contract in {contract.state.value} state")
        if evidence and (len(evidence) < self.min_dispute_evidence or len(evidence) > self.max_dispute_evidence):
            return (False, f"Invalid evidence count: {len(evidence)}")
        contract.state = EscrowState.DISPUTED
        contract.dispute_reason = reason
        contract.dispute_evidence = evidence or []
        contract.dispute_created_at = time.time()  # type: ignore[attr-defined]
        self.disputed_contracts.add(contract_id)
        log_info(f"Dispute created for contract: {contract_id} - {reason.value}")
        return (True, "Dispute created successfully")

    async def resolve_dispute(self, contract_id: str, resolution: dict[str, Any]) -> tuple[bool, str]:
        """Resolve dispute with specified outcome"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state != EscrowState.DISPUTED:
            return (False, f"Contract not in disputed state: {contract.state.value}")
        required_fields = ["winner", "client_refund", "agent_payment"]
        if not all(field in resolution for field in required_fields):
            return (False, "Invalid resolution format")
        winner = resolution["winner"]
        client_refund = Decimal(str(resolution["client_refund"]))
        agent_payment = Decimal(str(resolution["agent_payment"]))
        total_refund = client_refund + agent_payment
        if total_refund > contract.amount:
            return (False, "Refund amounts exceed contract amount")
        contract.resolution = resolution
        contract.state = EscrowState.RESOLVED
        contract.released_amount += agent_payment
        contract.refunded_amount += client_refund
        self.disputed_contracts.discard(contract_id)
        self.active_contracts.discard(contract_id)
        self._track_terminal_cache_entry(contract_id, contract)
        log_info(f"Dispute resolved for contract: {contract_id} - Winner: {winner}")
        return (True, "Dispute resolved successfully")

    async def refund_contract(self, contract_id: str, reason: str = "") -> tuple[bool, str]:
        """Refund contract to client"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state in [EscrowState.JOB_COMPLETED, EscrowState.RELEASED, EscrowState.REFUNDED, EscrowState.EXPIRED]:
            return (False, f"Cannot refund contract in {contract.state.value} state")
        refund_amount = contract.amount - contract.released_amount
        if refund_amount <= 0:
            return (False, "No amount available for refund")
        contract.state = EscrowState.REFUNDED
        contract.refunded_amount = refund_amount
        self.active_contracts.discard(contract_id)
        self.disputed_contracts.discard(contract_id)
        self._track_terminal_cache_entry(contract_id, contract)
        log_info(f"Contract refunded: {contract_id} - Amount: {refund_amount}")
        return (True, "Contract refunded successfully")

    async def expire_contract(self, contract_id: str) -> tuple[bool, str]:
        """Mark contract as expired"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if time.time() < contract.expires_at:
            return (False, "Contract has not expired yet")
        if contract.state in [EscrowState.RELEASED, EscrowState.REFUNDED, EscrowState.EXPIRED]:
            return (False, f"Contract already in final state: {contract.state.value}")
        if contract.state == EscrowState.FUNDED:
            return await self.refund_contract(contract_id, "Contract expired")
        contract.state = EscrowState.EXPIRED
        self.active_contracts.discard(contract_id)
        self.disputed_contracts.discard(contract_id)
        self._track_terminal_cache_entry(contract_id, contract)
        return (True, "Contract expired successfully")

    async def get_contract_info(self, contract_id: str) -> EscrowContract | None:
        """Get contract information"""
        contract = self.escrow_contracts.get(contract_id)
        if contract is not None:
            self.note_contract_read(contract_id)
        return contract

    async def get_contracts_by_client(self, client_address: str) -> list[EscrowContract]:
        """Get contracts for specific client"""
        return [contract for contract in self.escrow_contracts.values() if contract.client_address == client_address]

    async def get_contracts_by_agent(self, agent_address: str) -> list[EscrowContract]:
        """Get contracts for specific agent"""
        return [contract for contract in self.escrow_contracts.values() if contract.agent_address == agent_address]

    async def get_active_contracts(self) -> list[EscrowContract]:
        """Get all active contracts"""
        return [
            self.escrow_contracts[contract_id] for contract_id in self.active_contracts if contract_id in self.escrow_contracts
        ]

    async def get_disputed_contracts(self) -> list[EscrowContract]:
        """Get all disputed contracts"""
        return [
            self.escrow_contracts[contract_id]
            for contract_id in self.disputed_contracts
            if contract_id in self.escrow_contracts
        ]

    async def get_escrow_statistics(self) -> dict[str, Any]:
        """Get escrow system statistics"""
        total_contracts = len(self.escrow_contracts)
        active_count = len(self.active_contracts)
        disputed_count = len(self.disputed_contracts)
        state_counts: dict[str, int] = {}
        for contract in self.escrow_contracts.values():
            state = contract.state.value
            state_counts[state] = state_counts.get(state, 0) + 1
        total_amount = sum(contract.amount for contract in self.escrow_contracts.values())
        total_released = sum(contract.released_amount for contract in self.escrow_contracts.values())
        total_refunded = sum(contract.refunded_amount for contract in self.escrow_contracts.values())
        total_fees = total_amount - total_released - total_refunded
        return {
            "total_contracts": total_contracts,
            "active_contracts": active_count,
            "disputed_contracts": disputed_count,
            "state_distribution": state_counts,
            "total_amount": str(total_amount),
            "total_released": str(total_released),
            "total_refunded": str(total_refunded),
            "total_fees": str(total_fees),
        }

    async def add_milestone(
        self, contract_id: str, milestone_id: str, amount: Decimal, description: str = ""
    ) -> tuple[bool, str]:
        """Add a milestone to an escrow contract"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED]:
            return (False, "Contract is not in an active state")
        if len(contract.milestones) >= self.max_milestones:
            return (False, f"Maximum {self.max_milestones} milestones reached")
        if amount < self.min_milestone_amount:
            return (False, f"Milestone amount must be at least {self.min_milestone_amount}")
        milestone = {
            "milestone_id": milestone_id,
            "description": description,
            "amount": amount,
            "completed": False,
            "completed_at": None,
            "verified": False,
        }
        contract.milestones.append(milestone)
        return (True, "Milestone added successfully")

    async def report_agent_failure(self, contract_id: str, agent_address: str, reason: str) -> tuple[bool, str]:
        """Report agent failure for a contract"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.agent_address != agent_address:
            return (False, "Agent address mismatch")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED]:
            return (False, "Contract is not in an active state")
        failure_evidence = {
            "type": "agent_failure",
            "agent_address": agent_address,
            "reason": reason,
            "timestamp": time.time(),
        }
        contract.dispute_evidence.append(failure_evidence)
        if contract.state != EscrowState.DISPUTED:
            contract.state = EscrowState.DISPUTED
            contract.dispute_reason = DisputeReason.INCOMPLETE_WORK
            self.disputed_contracts.add(contract_id)
            self.active_contracts.discard(contract_id)
        return (True, "Agent failure reported successfully")

    async def fail_job(self, contract_id: str, reason: str = "") -> tuple[bool, str]:
        """Mark a job as failed and initiate refund"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED, EscrowState.DISPUTED]:
            return (False, "Contract is not in a failable state")
        contract.state = EscrowState.REFUNDED
        contract.dispute_reason = DisputeReason.TECHNICAL_ISSUES
        self.active_contracts.discard(contract_id)
        self.disputed_contracts.discard(contract_id)
        completed_amount = Decimal("0")
        for milestone in contract.milestones:
            if milestone.get("completed", False):
                completed_amount += milestone.get("amount", Decimal("0"))
        refund_amount = contract.amount - completed_amount - contract.released_amount
        contract.refunded_amount = refund_amount
        self._track_terminal_cache_entry(contract_id, contract)
        return (True, f"Job failed, refund amount: {refund_amount}")

    async def reassign_job(self, contract_id: str, new_agent_address: str) -> tuple[bool, str]:
        """Reassign a job to a new agent"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, "Contract not found")
        if contract.state not in [EscrowState.FUNDED, EscrowState.JOB_STARTED, EscrowState.DISPUTED]:
            return (False, "Contract is not in a reassignable state")
        old_agent = contract.agent_address
        contract.agent_address = new_agent_address
        for milestone in contract.milestones:
            milestone["completed"] = False
            milestone["completed_at"] = None
            milestone["verified"] = False
        contract.current_milestone = 0
        if contract.state == EscrowState.DISPUTED:
            contract.state = EscrowState.JOB_STARTED
            self.disputed_contracts.discard(contract_id)
            self.active_contracts.add(contract_id)
        return (True, f"Job reassigned from {old_agent} to {new_agent_address}")

    async def process_refund(self, contract_id: str) -> tuple[bool, Decimal]:
        """Process refund for a contract"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (False, Decimal("0"))
        refund_amount = contract.amount - contract.released_amount
        contract.refunded_amount = refund_amount
        contract.state = EscrowState.REFUNDED
        self.active_contracts.discard(contract_id)
        self.disputed_contracts.discard(contract_id)
        self._track_terminal_cache_entry(contract_id, contract)
        return (True, refund_amount)

    async def process_partial_payment(self, contract_id: str) -> tuple[Decimal, Decimal]:
        """Process partial payment based on completed milestones"""
        contract = self.escrow_contracts.get(contract_id)
        if not contract:
            return (Decimal("0"), Decimal("0"))
        completed_amount = Decimal("0")
        for milestone in contract.milestones:
            if milestone.get("completed", False):
                completed_amount += milestone.get("amount", Decimal("0"))
        fee = completed_amount * Decimal("0.025")
        agent_payment = completed_amount - fee
        client_refund = contract.amount - completed_amount
        contract.released_amount += agent_payment
        contract.refunded_amount = client_refund
        return (agent_payment, client_refund)


escrow_manager: EscrowManager | None = None


def get_escrow_manager() -> EscrowManager | None:
    """Get global escrow manager"""
    return escrow_manager


def create_escrow_manager() -> EscrowManager:
    """Create and set global escrow manager"""
    global escrow_manager
    escrow_manager = EscrowManager()
    return escrow_manager
