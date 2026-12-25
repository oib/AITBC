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
  are paying — ``transaction_hash`` set, including in-flight claims), plus
  approved rows still inside their payment window. An automatic approval
  lapses after ONE HOUR (#5253, operator decision): it can never be spent
  past that point and stops counting against the budgets, so junk
  registrations can squat the budget for at most an hour a round — not the
  24 hours the row TTL once gave them. The budget is re-checked at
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
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS, ait_to_units, format_ait

from ..monitoring.prometheus_metrics import metrics_registry

logger = get_logger(__name__)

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
# The window-sum reads and the row write are serialized: /register runs
# ``decide`` inside ``BEGIN IMMEDIATE`` and the WS grant path claims inside
# ``_budgeted_claim_coin_request``'s ``BEGIN IMMEDIATE`` — SQLite admits one
# writer at a time, so racing callers cannot each see the same pre-insert
# sum (#1580, #1658).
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


# #4223: ONE predicate for "automatic grants that count against the rolling
# budget" — the HTTP policy session and the WebSocket first-grant claim gate
# execute this exact SQL through the sqlite driver so the two paths can never
# drift apart again.
#
# #5170: the window counts money by when it LEAVES, not by when the request
# was registered. Two disjoint row classes count:
#   1. paid or in-flight rows (``transaction_hash`` set — a settled hash or a
#      ``claiming:`` marker) whose payment time falls inside the window.
#      Payment time is ``executed_at`` — written when the claim first lands —
#      falling back to ``created_at`` for rows paid before the column existed.
#      Expiry does NOT lift a payment out of the window: expires_at is the
#      execution deadline, meaningless once money has moved.
#   2. approved, still-open, unpaid rows — money committed but not yet moving.
#      They count in full while open so a batch of approvals cannot all pay at
#      once through a window none of them was registered in; an approved row
#      that expires unpaid can never be spent and stops counting (#1579).

# The two window modes share the per-row fee accounting and differ in exactly
# one clause: whether approved-open-unpaid rows count. The admission gate
# (decide, WS first-grant claim) counts them — the auditor's window — so
# commitments can never over-approve the budget; the pay-time gate counts only
# money moving, because open rows have not cost anything yet and counting them
# there would deadlock every over-committed legacy state without making a
# single payment safer (#5170 analysis: admission already bounds what can be
# committed, so payments of admitted rows can never overspend).
# The fee multiplier binds as a parameter like every other value in this
# query — nothing is interpolated into the SQL text at all.
_AUTO_GRANTED_WINDOW_CORE = (
    "SELECT COALESCE(SUM(amount) + COUNT(*) * ?, 0) FROM coin_requests WHERE "
    "status = 'APPROVED' AND approval_mode = 'automatic' "
)

# Paid-or-in-flight rows whose payment time falls inside the window — shared
# by both modes. Expiry does NOT lift a payment out: expires_at is the
# execution deadline, meaningless once money has moved.
_PAID_IN_WINDOW_CLAUSE = "(transaction_hash IS NOT NULL AND julianday(COALESCE(executed_at, created_at)) >= julianday(?))"

# Approved, still-open, unpaid rows — committed money not yet moving.
_OPEN_CLAUSE = "(transaction_hash IS NULL AND (expires_at IS NULL OR julianday(expires_at) > julianday(?)))"

# The auditor's window (#5170): what was paid in it, plus what is approved and
# still open. Params: (fee_units, since_iso, now_iso) — julianday-parseable timestamps.
AUTO_GRANTED_SPEND_SQL = _AUTO_GRANTED_WINDOW_CORE + "AND (" + _PAID_IN_WINDOW_CLAUSE + " OR " + _OPEN_CLAUSE + ")"

# The pay-time window: what was paid in it, nothing else. Params as above.
AUTO_GRANTED_PAID_SQL = _AUTO_GRANTED_WINDOW_CORE + "AND " + _PAID_IN_WINDOW_CLAUSE


def _auto_granted_since(session: Session, since: datetime, paid_only: bool = False) -> int:
    """What the rolling window counts against the auto-grant budget since `since`.

    #5170: payments count by their payment time (``executed_at``, falling back
    to ``created_at`` for pre-column rows) — plus the per-grant transaction
    fee. ``paid_only=False`` is the admission window: it adds what is approved
    and still open (the auditor's window), so commitments can never
    over-approve the budget. ``paid_only=True`` is the pay-time window —
    money moving only; open rows have not cost anything yet, and counting
    them at payment time would deadlock over-committed legacy states without
    making a single payment safer.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    total = (
        session.connection()
        .exec_driver_sql(
            AUTO_GRANTED_PAID_SQL if paid_only else AUTO_GRANTED_SPEND_SQL,
            # the pay-time window has no expiry clause — `since` is its only time slot
            (int(DEFAULT_TX_FEE_UNITS), since.replace(tzinfo=None).isoformat())
            if paid_only
            else (int(DEFAULT_TX_FEE_UNITS), since.replace(tzinfo=None).isoformat(), now.isoformat()),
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


# #4224: ONE probe for "an approved grant that still counts as prior" —
# ``/register``'s ``has_prior_grant`` and both WebSocket prior-grant probes
# must agree: a row counts when it is unexpired OR paid
# (``transaction_hash`` set — settled hash or in-flight ``claiming:``
# marker). An approved row that expired unpaid can never be spent, so it
# stops blocking (#1579); a paid row counts forever (#3404). Before this,
# the WS probes counted expired-unpaid rows and parked lapsed wallets on
# the repeat strategy while ``/register`` let them through.
#
# #5171: attribution is no longer bare sender-or-wallet. Both request fields
# are free strings on the open follower route, and the bare match let a
# stranger squat a victim's first grant by naming the victim's wallet — or
# the victim's agent id with the stranger's own wallet. A row now counts
# against a probe only when it is the probe's own exact pair (retries and
# repeat asks by the same author) or when the row is PROVEN — stamped at
# creation because the caller authenticated as the agent it named, or the
# server wrote the row for an authenticated agent. Proven rows keep the
# strong sender-or-wallet attribution the ceiling needs: they can only
# exist for the party they name, so the match cannot transfer across
# strangers. The trade is deliberate and documented: without caller
# authentication, same-wallet-multi-pay by pair-renaming and the
# wallet-squat are irreducible mirror images — the auditor chose victim
# protection, and the budgets plus the identity binding remain the outer
# drain defenses.
# Params: (now_iso, sender, *wallet_spellings, sender, *wallet_spellings).
def prior_grant_probe_sql(n_wallet_spellings: int) -> str:
    """Shared prior-grant EXISTS probe; ``n_wallet_spellings`` ``?`` slots per clause."""
    placeholders = ",".join("?" * n_wallet_spellings)
    # The f-string interpolates a run of `?` placeholders, never a value —
    # every address still arrives through the parameter tuple.
    return (
        "SELECT 1 FROM coin_requests WHERE status = 'APPROVED' "  # nosec
        "AND ((expires_at IS NULL OR julianday(expires_at) > julianday(?)) "
        "OR transaction_hash IS NOT NULL) "
        f"AND ((sender = ? AND lower(wallet_address) IN ({placeholders})) "
        f"OR (sender_proven = 1 AND (sender = ? OR lower(wallet_address) IN ({placeholders})))) LIMIT 1"
    )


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

    Rows past their ``expires_at`` do not count *unless they were paid*:
    an approved grant that expired unexecuted can never be spent, so
    treating it as a prior grant would block the pair forever (#1579).
    A paid row (``transaction_hash`` set — a settled hash or an in-flight
    ``claiming:`` marker) counts forever, matching the WS path's
    ``_has_received_initial_coins`` — otherwise the same wallet or sender
    is auto-granted again every day the row ages past ``expires_at``
    (#3404).
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    spellings = address_spellings(wallet_address)
    return (
        session.connection()
        .exec_driver_sql(
            prior_grant_probe_sql(len(spellings)),
            # the probe matches the exact pair first, then the proven
            # strong-attribution clause — same (sender, spellings) in both
            (now.isoformat(), sender, *spellings, sender, *spellings),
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


def _budget_trip_reason(session: Session, amount: int, paid_only: bool = False) -> str | None:
    """``None`` when ``amount`` fits both rolling auto-grant budgets.

    Shared by ``decide`` (advisory, at registration) and
    ``auto_execute_budget_allows`` (enforced, at payment): gauges, trip
    metrics and warnings are emitted here exactly once per check.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    hour_spent = _auto_granted_since(session, now - timedelta(hours=1), paid_only)
    day_spent = _auto_granted_since(session, now - timedelta(hours=24), paid_only)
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

    ``decide`` approves cheaply, which moves the real bound here, where the
    payment happens. This gate reads the paid-only window (#5170): payments
    count by payment time, and since the admission gate never lets
    commitments exceed the budget, bounding money-in-motion is the complete
    enforcement — no payment of an admitted row can overspend, and no
    over-committed legacy state deadlocks. Operator-approved (``manual``)
    rows never reach this gate: a human already said pay.
    """
    reason = _budget_trip_reason(session, amount, paid_only=True)
    if reason is not None:
        return False, reason
    return True, "within the automatic budget"


def decide(
    session: Session, sender: str, amount: int, wallet_address: str, sender_proven: int = 0
) -> tuple[CoinRequestStatus, str]:
    """Return the status a newly registered request should take, and why.

    The reason is returned rather than logged here so the caller can hand it back to whoever
    registered the request — an operator who can see "over the automatic ceiling" knows to go
    and approve it, where a bare `pending` tells them nothing.

    #5253 (operator decision, 24 Dec): automatic approval requires the caller
    to have proven key-holding of the receiving wallet — ``sender_proven``
    is stamped at registration only when the signed/login principal carries
    the registry-bound identity the payout names. Everything else is still
    recorded, but it waits for a human: the free-string sender/wallet pair
    otherwise lets one registered wallet collect the whole automatic budget
    under invented sender names, and lets a stranger block honest agents by
    naming their wallet. This gate does not depend on
    ``AGENT_MSG_SIGNATURE_MODE`` — the proof requirement is coin policy, not
    message-signing posture.
    """
    ceiling = auto_approve_ceiling()

    if ceiling == 0:
        return CoinRequestStatus.PENDING, "automatic approval is disabled on this hub"
    if amount > ceiling:
        return (
            CoinRequestStatus.PENDING,
            f"amount {format_ait(amount)} is above the automatic ceiling of {format_ait(ceiling)}",
        )
    if not sender_proven:
        return (
            CoinRequestStatus.PENDING,
            "the caller did not prove it holds the receiving wallet — sign the request with the wallet key",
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
