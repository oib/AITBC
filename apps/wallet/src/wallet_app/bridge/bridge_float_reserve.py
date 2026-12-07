"""ETH float reserve accounting for the bridge withdrawal lane (#3803 split).

Extracted from ``bridge_withdraw_monitor`` under the module-size ratchet:
the reserve/float domain — pending-withdrawal, sell-lock, exchange
settlement and prepaid-deposit terms summed into the shared bridge-wallet
liability — lives here so the monitor file stays under the 2000-line
ceiling. ``bridge_withdraw_monitor`` re-exports every public name, so
``wdm._pending_eth_reserve`` / ``wdm.ReserveUnknownError`` callers and tests
resolve exactly as before.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any, cast

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


class ReserveUnknownError(RuntimeError):
    """#3072: a reserve term could not be read — the float gate must fail
    closed. An unknown reserve is an operator page, not a zero."""


class ReserveQueuedError(RuntimeError):
    """#3331: a reserve/cap gate refused the release — the row was parked
    in 'insufficient_reserve' and must be retried later, never resolved
    as a release failure. Supersedes #3328's InsufficientReserveError:
    same park-and-retry mechanism, now covering the whole cap family."""


def _reserve_unknown(term: str, exc: BaseException) -> None:
    logger.critical(
        "ETH float reserve term %r UNKNOWN (%s: %s) — outgoing ETH payouts fail closed this pass",
        term,
        type(exc).__name__,
        exc,
    )
    raise ReserveUnknownError(f"ETH reserve term {term!r} unreadable: {exc}") from exc


def _reserve_term(term: str, reader: Any, *args: Any, missing_table_zero: bool = True, **kwargs: Any) -> Decimal:
    """#3072: classify one reserve term as unprovisioned / healthy / unknown.

    ``missing_table_zero`` covers pre-feature databases that legitimately
    lack the term's tables (pre-ETH-10 sell locks, pre-phase-3 exchange
    settlements) — ``no such table`` is zero liability there. Every other
    read failure — lock contention, corrupt file, permission drift, a
    missing table where the schema should exist — is UNKNOWN and
    propagates as :class:`ReserveUnknownError` so payout lanes fail
    closed instead of paying out custodied funds they cannot see.
    """
    try:
        return cast(Decimal, reader(*args, **kwargs))
    except sqlite3.OperationalError as e:
        if missing_table_zero and "no such table" in str(e).lower():
            return Decimal("0")
        _reserve_unknown(term, e)
    # any read fault is unknown, never zero
    except Exception as e:  # noqa: BLE001
        _reserve_unknown(term, e)
    raise AssertionError("unreachable")  # pragma: no cover


def _pending_eth_reserve(
    exclude_sell_lock: str | None = None,
    exclude_settlement: str | None = None,
    exclude_withdrawal: str | None = None,
    exclude_trade_id: int | None = None,
) -> Decimal:
    """Sum of ETH currently allocated to live withdrawal obligations.

    The withdrawal term covers 'pending'-family rows plus 'awaiting_depth'
    rows carrying their #3338 reserve estimate; 'failed' rows are excluded
    (ETH proven unsent — only the AIT refund remains, which draws on the
    AIT side). Also includes pending sell-escrow locks (ETH-10), open
    exchange settlements (ETH-8 phase 3), uncommitted exchange prepaid
    deposits (#3045), uncredited exchange-prepay deposits (#3369), and
    buyer ETH committed to matched trades that have not settled or been
    refunded (#3367): all lanes draw from the same bridge-wallet float, so
    each side's reserve check must see the others' claims.

    ``exclude_sell_lock``/``exclude_settlement`` (#2894) let a release
    pass discount the row it is about to pay — that row's eth_amount is
    already inside the payment's ``required``, so leaving it in the
    reserve double-counts it and max-size releases can never clear the
    available-balance gate. ``exclude_withdrawal`` (#3329) is the same
    discount for the withdrawals term: the row being released is 'pending'
    and its amount_eth sits in both ``required`` and this sum.
    ``exclude_trade_id`` extends the same discount to the committed-trades
    term: the excluded settlement's trade would otherwise still be summed
    from the exchange mirror.

    #3072: every term is three-state — unprovisioned (zero), healthy
    (value), unknown (read failure). Unknown raises
    :class:`ReserveUnknownError`; the payout lanes let it propagate so a
    database fault blocks releases instead of silently spending custodied
    liabilities.
    """
    from .bridge_db import (
        get_exchange_pending_eth_reserve,
        get_exchange_prepay_eth_reserve,
        get_pending_withdrawals,
        get_sell_pending_eth_reserve,
    )

    # #4374: missing_table_zero=False — eth_withdrawals is a core ledger
    # table init_db creates unconditionally; "no such table" here means a
    # corrupt/partial schema or a wrong DB path, not an unprovisioned
    # feature. Unknown must fail closed, not reserve zero.
    withdraw_sum = _reserve_term(
        "withdrawals",
        lambda: Decimal(
            sum(
                (
                    Decimal(w["amount_eth"])
                    for w in get_pending_withdrawals()
                    if exclude_withdrawal is None or w["ait_tx_hash"] != exclude_withdrawal
                ),
                Decimal("0"),
            )
        ),
        missing_table_zero=False,
    )
    sell_sum = _reserve_term(
        "sell_locks",
        get_sell_pending_eth_reserve,
        exclude_ait_tx_hash=exclude_sell_lock,
    )
    exchange_sum = _reserve_term(
        "exchange_settlements",
        get_exchange_pending_eth_reserve,
        exclude_id=exclude_settlement,
    )
    # #3045: open funded BUY debits are prepaid ETH sitting in this same
    # float — deposits minus committed trade cost is still claimable
    # backing, invisible to the settlement-rows term until a trade
    # matches. Lazy import: exchange_settlement_monitor imports this
    # module, so a top-level import would cycle. missing_table_zero=False:
    # an exchange.db that exists but lacks the prepaid tables is a schema
    # mismatch — unknown, not unprovisioned.
    from .exchange_settlement_monitor import (
        exchange_committed_unsettled_eth,
        exchange_prepaid_float_liability,
    )

    prepaid_sum = _reserve_term(
        "exchange_prepaid",
        exchange_prepaid_float_liability,
        missing_table_zero=False,
    )
    # #3367: buyer ETH committed to matched trades is owed even while no
    # settlement row exists yet (no payout address, unlinked trade,
    # match-to-row window) and while the row sits outside the reserve
    # statuses (the refund lane). The exchange-side trades sum covers every
    # settlement_state whose commitment is still held — post-#3366 'failed'
    # releases it like 'refunded' — and trades already inside the row
    # reserve are skipped there so nothing counts twice.
    committed_sum = _reserve_term(
        "exchange_committed_trades",
        exchange_committed_unsettled_eth,
        exclude_trade_id=exclude_trade_id,
        missing_table_zero=False,
    )
    # #3369: exchange_prepay deposits sit in this same float from arrival
    # until the prepaid_credit lands (or an operator resolves them) —
    # uncredited rows are user money no other term sees. Credited rows
    # are excluded inside the helper: exchange_prepaid already counts
    # them, so both terms together never double-reserve.
    # #4374: missing_table_zero=False — the term reads eth_deposits and
    # exchange_monitor_marks, both core tables init_db creates
    # unconditionally; a missing one is schema damage, not an
    # unprovisioned feature.
    prepay_sum = _reserve_term(
        "exchange_prepay_deposits",
        get_exchange_prepay_eth_reserve,
        missing_table_zero=False,
    )
    return withdraw_sum + sell_sum + exchange_sum + prepaid_sum + committed_sum + prepay_sum
