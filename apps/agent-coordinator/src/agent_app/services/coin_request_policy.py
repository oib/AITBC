"""How much the hub will pay an agent without a human saying so (V23-62).

The hub already had this rule, in `websocket.agent_stream.request_coins_handler`: an agent's
first request is granted automatically, anything after that waits for manual approval. That
rule lived inside the WebSocket handler because the WebSocket was the only way to create a
request. Registration is a second way in, so the rule moves somewhere both can reach.

The rule is what makes registration safe to expose. Without it, a caller could register a
request for any amount and immediately execute it, which is the defect the execute fix closed
wearing a second coat of paint. With it, the shared API key buys a request *subject to policy*
rather than a payment, and anything outside the policy needs a hub operator.

V23 review addendum: the per-identity rule alone is not enough — `sender` and
`wallet_address` are caller-supplied and cost nothing to mint, so "one grant per
pair" is "one grant per fresh pair". Two further bounds apply (#3401):

* auto-approval requires ``wallet_address`` to match the ``identity_address``
  of a *registered* agent — the cryptographic agent_id→wallet binding proven
  at agent registration. Arbitrary strings no longer auto-approve; they park
  at manual review.
* the rolling hourly/daily budgets count only grants that actually paid (or
  are paying — ``transaction_hash`` set, including in-flight claims). An
  approved row nobody executes consumes nothing, so junk registrations cannot
  squat the budget and freeze onboarding; the budget is re-checked at
  ``/execute`` for ``approval_mode='automatic'`` rows, which is where the
  payment actually happens.

Marketplace GPU spend and agent session caps are enforced separately on
coordinator-api (``/v1/agent-identity/.../spend-sessions``, AGENT-SPEND-A-1).
Coin-request auto-approve budgets here do not replace those session limits.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import InvalidOperation

from sqlalchemy import ColumnElement, func, or_
from sqlalchemy.orm import Session

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.models import CoinRequest, CoinRequestStatus
from aitbc.utils.units import ait_to_units, format_ait

from ..monitoring.prometheus_metrics import metrics_registry

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
import sqlite3

_OPS_ERRORS += (sqlite3.Error,)

# 3 AIT in compute-units — matches INITIAL_COIN_AMOUNT in websocket.agent_stream, which is the
# grant the hub makes automatically.
DEFAULT_AUTO_APPROVE_MAX = ait_to_units(3)  # COIN_REQUEST_AUTO_APPROVE_MAX is set in AIT

# Rolling-window budgets for automatic grants. The per-identity rule stops
# repeats, but `sender` is a caller-supplied string and `wallet_address` is
# free to mint — nothing proves either, so "one grant per agent and wallet" is
# one grant per fresh pair. Without an aggregate cap a loop of novel pairs
# drains the faucet at request speed: 3 AIT each, hundreds a minute. The
# budget bounds the worst case whatever the identities are: past it, requests
# wait for an operator. Defaults cover a fleet-onboarding burst (four nodes
# registered within seconds on 2026-09-09) many times over.
#
# The check reads the window sum before the caller's row is written, so it is
# an advisory bound rather than an invariant: N racing registrations can each
# see the pre-insert sum. Overshoot is bounded by concurrent callers — the
# per-IP rate limit on /register keeps that small — versus the unbounded drain
# this closes.
DEFAULT_AUTO_BUDGET_PER_HOUR = ait_to_units(24)  # ~8 maximum-size grants
DEFAULT_AUTO_BUDGET_PER_DAY = ait_to_units(60)  # ~20 maximum-size grants

# Baseline both budget-trip series at zero: Prometheus treats the first
# sample of a new series as the baseline, so a counter that only appears at
# the moment it fires never registers an increase() — the alert would be
# silent on exactly the event it exists for.
_budget_trips_baseline = metrics_registry.counter(
    "coin_request_auto_budget_trips_total", "Requests parked by an exhausted automatic budget", ["window"]
)
_budget_trips_baseline.inc(0, window="hourly")
_budget_trips_baseline.inc(0, window="daily")


def _env_ait(name: str, default_units: int) -> int:
    """Read an env var holding an AIT amount and return compute-units."""
    raw = os.getenv(name)
    if raw is None:
        return default_units
    try:
        units = ait_to_units(raw.strip())
    except (InvalidOperation, ValueError, OverflowError):
        logger.warning("%s=%r is not a decimal AIT amount; using %s units", name, raw, default_units)
        return default_units
    return max(units, 0)


def auto_approve_ceiling() -> int:
    """The largest amount the hub will approve without a human.

    `COIN_REQUEST_AUTO_APPROVE_MAX` is an AIT amount (decimals allowed, e.g. `3` or `2.5`).
    Set it to 0 to turn automatic approval off entirely, which makes every registered request
    wait for an operator.
    """
    return _env_ait("COIN_REQUEST_AUTO_APPROVE_MAX", DEFAULT_AUTO_APPROVE_MAX)


def auto_budget_per_hour() -> int:
    """The most the faucet may auto-grant in any rolling hour.

    `COIN_REQUEST_AUTO_BUDGET_PER_HOUR` is an AIT amount (decimals allowed, e.g. `24` or
    `0.5`); `0` parks every request at manual review (same effect as disabling the
    ceiling). The per-day knob is `COIN_REQUEST_AUTO_BUDGET_PER_DAY`.
    """
    return _env_ait("COIN_REQUEST_AUTO_BUDGET_PER_HOUR", DEFAULT_AUTO_BUDGET_PER_HOUR)


def auto_budget_per_day() -> int:
    """The most the faucet may auto-grant in any rolling day (AIT amount, `0` disables)."""
    return _env_ait("COIN_REQUEST_AUTO_BUDGET_PER_DAY", DEFAULT_AUTO_BUDGET_PER_DAY)


def agent_db_granted_since(db_path: str, since_iso: str) -> int | None:
    """Same rolling-window sum against the websocket handler's agent SQLite DB.

    The /register budget reads CoinRequest rows; REQUEST_COINS grants write
    ``agent_coin_requests.db`` through raw sqlite3, so the main-DB window never
    saw them — the bypass this closes (#837). Rows created before the fix count
    too (same table, same approval_mode='automatic'). Missing DB or unreadable
    file fails OPEN with 0: the pre-fix behaviour was no check at all, and a
    vanished store must not block the grant path outright.
    """
    import sqlite3
    import time

    if not os.path.exists(db_path):
        return 0
    # #1658 sibling: this read opens the same ledger file, so it races the
    # same fresh-file journal_mode/CREATE window — busy_timeout does not
    # cover it. Retry briefly on 'database is locked' before failing open.
    last_error: Exception | None = None
    for attempt in range(10):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(db_path, timeout=30)
            # #1560: WAL + busy_timeout on the coin-request ledger.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            total = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM coin_requests WHERE status = 'APPROVED' "
                "AND approval_mode = 'automatic' AND julianday(created_at) >= julianday(?)",  # static SQL, param tuple
                (since_iso,),
            ).fetchone()[0]
            conn.close()
            return int(total or 0)
        except _OPS_ERRORS as e:
            last_error = e
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            locked = isinstance(e, sqlite3.OperationalError) and "locked" in str(e).lower()
            if not locked or attempt + 1 >= 10:
                break
            time.sleep(0.05 * (attempt + 1))
    logger.debug("coin-request ledger unreadable at %s: %s", db_path, last_error)
    return 0


def ws_budget_allows(db_path: str, amount: int) -> tuple[bool, str]:
    """The hourly/daily auto-grant budgets applied to the websocket grant path.

    Same env knobs and trip metric as the /register check; on a trip the caller
    parks the request for manual review instead of signing.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    hour_spent = agent_db_granted_since(db_path, (now - timedelta(hours=1)).isoformat())
    day_spent = agent_db_granted_since(db_path, (now - timedelta(hours=24)).isoformat())
    if hour_spent is None or day_spent is None:
        # The ledger could not be read: paying blind is the failure this
        # budget exists to stop, so park the request for manual review.
        return False, "the coin-request ledger is unreadable — request parked for manual review"
    metrics_registry.gauge("coin_request_auto_granted_window", "Automatic coin grants in the rolling window", ["window"]).set(
        float(hour_spent), window="hourly"
    )
    metrics_registry.gauge("coin_request_auto_granted_window", "Automatic coin grants in the rolling window", ["window"]).set(
        float(day_spent), window="daily"
    )
    if hour_spent + amount > auto_budget_per_hour():
        metrics_registry.counter(
            "coin_request_auto_budget_trips_total", "Requests parked by an exhausted automatic budget", ["window"]
        ).inc(window="hourly")
        logger.warning(
            "WS coin-request hourly budget exceeded: %s + %s > %s — parked for review",
            hour_spent,
            amount,
            auto_budget_per_hour(),
        )
        return False, "the automatic hourly budget is exhausted"
    if day_spent + amount > auto_budget_per_day():
        metrics_registry.counter(
            "coin_request_auto_budget_trips_total", "Requests parked by an exhausted automatic budget", ["window"]
        ).inc(window="daily")
        logger.warning(
            "WS coin-request daily budget exceeded: %s + %s > %s — parked for review", day_spent, amount, auto_budget_per_day()
        )
        return False, "the automatic daily budget is exhausted"
    return True, "within the automatic budget"


def _unexpired() -> ColumnElement[bool]:
    """Rows whose ``expires_at`` has not passed (NULL tolerated for legacy rows).

    An approved request past its TTL can no longer be executed (#1579), so it
    must not keep blocking re-registration or consuming rolling budget.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    # julianday() on both sides: created_at/expires_at historically mixed the
    # ORM's 'YYYY-MM-DD HH:MM:SS' storage with the WS writer's isoformat 'T'
    # rows, and a raw TEXT compare mis-orders the two encodings (#3403).
    return or_(
        CoinRequest.expires_at.is_(None),
        func.julianday(CoinRequest.expires_at) > func.julianday(now),
    )


def _auto_granted_since(session: Session, since: datetime) -> int:
    """Total amount auto-approved *and paid* since `since` (naive-UTC created_at).

    #3401: only rows with ``transaction_hash`` set count — a settled tx hash or
    # an in-flight ``claiming:`` marker both mean money committed or committing.
    # Approved rows nobody ever executes are junk registrations squatting the
    # budget; they no longer consume it. The pay-time gate in
    # ``auto_execute_budget_allows`` keeps the drain bounded.
    """
    total = (
        session.query(func.coalesce(func.sum(CoinRequest.amount), 0))
        .filter(
            CoinRequest.status == CoinRequestStatus.APPROVED,
            CoinRequest.approval_mode == "automatic",
            func.julianday(CoinRequest.created_at) >= func.julianday(since),
            CoinRequest.transaction_hash.isnot(None),
            _unexpired(),
        )
        .scalar()
    )
    return int(total or 0)


def address_spellings(address: str) -> list[str]:
    """The canonical 0x spelling of an address, for a case-insensitive lookup.

    The hub now stores and accepts only EIP-55 secp256k1/EVM addresses, so the
    prior-grant check only needs the canonical `0x` form. `canonical_address`
    returns that form for valid 0x addresses and lowercases anything else, so
    non-address strings (such as node ids that also reach this field) are still
    matched as themselves.
    """
    return [canonical_address(address).lower()]


def has_prior_grant(session: Session, sender: str, wallet_address: str) -> bool:
    """Has this destination — or this agent — already been granted coins?

    Counts approved requests whether or not they have been executed yet. `agent_stream` counts
    only executed ones, which is safe there because it signs immediately — the gap between
    approving and paying is microseconds. Here the gap is however long the operator takes to
    run `execute`, so counting only executed requests would let an agent register twice, collect
    two approvals and spend both.

    Keyed on the destination as well as the sender, because `sender` is a self-declared string
    in the registration body and nothing ties it to an identity. Keying on it alone meant a
    caller could collect a second automatic grant to the same wallet just by renaming itself,
    which is how `req-follower-1782118019-v2` auto-approved after `req-follower-1782118019`
    had already been granted: same `wallet_address`, `sender` changed from `follower` to
    `follower-ait-reset` (V23-67). The wallet is the thing that receives the money, so it is
    the thing the ceiling has to be counted against.

    The sender check stays as well. It costs one clause and catches an agent asking twice for
    two different wallets, which the destination check alone would allow.

    Rows past their ``expires_at`` do not count: an approved grant that expired
    unexecuted can never be spent, so treating it as a prior grant would block
    the pair forever (#1579).
    """
    return (
        session.query(CoinRequest)
        .filter(
            CoinRequest.status == CoinRequestStatus.APPROVED,
            _unexpired(),
            or_(
                CoinRequest.sender == sender,
                func.lower(CoinRequest.wallet_address).in_(address_spellings(wallet_address)),
            ),
        )
        .first()
        is not None
    )


def _registered_identity_wallets() -> set[str] | None:
    """Canonical wallets of agents holding a proven identity binding.

    ``AgentInfo.identity_address`` is established by the signed-proof
    registration flow — an outsider cannot mint it as a bare string the way
    they can mint ``sender``/``wallet_address`` request fields. ``None`` when
    the registry is unavailable: auto-approval must fail closed.
    """
    from .. import state

    registry = state.agent_registry
    if registry is None:
        return None
    return {canonical_address(info.identity_address).lower() for info in registry.agents.values() if info.identity_address}


def wallet_binding_block_reason(wallet_address: str) -> str | None:
    """Why ``wallet_address`` may not auto-approve, or ``None`` when bound.

    #3401: the published ``FOLLOWER_API_KEY`` opens ``/register`` to anyone,
    # and both request fields are free strings — without this check "one grant
    per fresh pair" is still "one grant per invented pair". Requiring the
    payout wallet to be a registered agent's proven ``identity_address`` ties
    auto-approval to an identity that cost a signed registration, not a
    keystroke.
    """
    bound = _registered_identity_wallets()
    if bound is None:
        return "the agent registry is unavailable — cannot verify the wallet binding"
    if canonical_address(wallet_address).lower() not in bound:
        return f"{wallet_address} is not bound to a registered agent identity"
    return None


def _budget_trip_reason(session: Session, amount: int) -> str | None:
    """``None`` when ``amount`` fits both rolling auto-grant budgets.

    Shared by ``decide`` (advisory, at registration) and
    ``auto_execute_budget_allows`` (enforced, at payment): gauges, trip
    metrics and warnings are emitted here exactly once per check.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    hour_spent = _auto_granted_since(session, now - timedelta(hours=1))
    day_spent = _auto_granted_since(session, now - timedelta(hours=24))
    # Expose the running totals — alerting watches these rather than journals.
    metrics_registry.gauge("coin_request_auto_granted_window", "Automatic coin grants in the rolling window", ["window"]).set(
        float(hour_spent), window="hourly"
    )
    metrics_registry.gauge("coin_request_auto_granted_window", "Automatic coin grants in the rolling window", ["window"]).set(
        float(day_spent), window="daily"
    )
    if hour_spent + amount > auto_budget_per_hour():
        metrics_registry.counter(
            "coin_request_auto_budget_trips_total", "Requests parked by an exhausted automatic budget", ["window"]
        ).inc(window="hourly")
        logger.warning(
            "Automatic coin-request hourly budget exceeded: %s already granted + %s requested > %s. "
            "Request parks at manual review. Sustained trips mean either a fleet-wide rollout or a "
            "drain attempt — check the sender/wallet mix before approving.",
            hour_spent,
            amount,
            auto_budget_per_hour(),
        )
        return "the automatic hourly budget is exhausted"

    if day_spent + amount > auto_budget_per_day():
        metrics_registry.counter(
            "coin_request_auto_budget_trips_total", "Requests parked by an exhausted automatic budget", ["window"]
        ).inc(window="daily")
        logger.warning(
            "Automatic coin-request daily budget exceeded: %s already granted + %s requested > %s. "
            "Request parks at manual review.",
            day_spent,
            amount,
            auto_budget_per_day(),
        )
        return "the automatic daily budget is exhausted"
    return None


def auto_execute_budget_allows(session: Session, amount: int) -> tuple[bool, str]:
    """Pay-time budget gate for ``approval_mode='automatic'`` rows (#3401).

    ``decide`` approves cheaply — approval reserves nothing, so unpaid rows
    cannot squat the budget — which moves the real bound here, where the
    payment happens. Only grants that paid (or are paying) count, per
    ``_auto_granted_since``. Operator-approved (``manual``) rows never reach
    this gate: a human already said pay.
    """
    reason = _budget_trip_reason(session, amount)
    if reason is not None:
        return False, reason
    return True, "within the automatic budget"


def decide(session: Session, sender: str, amount: int, wallet_address: str) -> tuple[CoinRequestStatus, str]:
    """Return the status a newly registered request should take, and why.

    The reason is returned rather than logged here so the caller can hand it back to whoever
    registered the request — an operator who can see "over the automatic ceiling" knows to go
    and approve it, where a bare `pending` tells them nothing.
    """
    ceiling = auto_approve_ceiling()

    if ceiling == 0:
        return CoinRequestStatus.PENDING, "automatic approval is disabled on this hub"
    if amount > ceiling:
        return (
            CoinRequestStatus.PENDING,
            f"amount {format_ait(amount)} is above the automatic ceiling of {format_ait(ceiling)}",
        )
    binding_reason = wallet_binding_block_reason(wallet_address)
    if binding_reason is not None:
        return CoinRequestStatus.PENDING, binding_reason
    if has_prior_grant(session, sender, wallet_address):
        return CoinRequestStatus.PENDING, f"{sender} or {wallet_address} has already been granted coins"

    budget_reason = _budget_trip_reason(session, amount)
    if budget_reason is not None:
        return CoinRequestStatus.PENDING, budget_reason

    return CoinRequestStatus.APPROVED, "first grant for this agent and wallet, within the automatic ceiling"
