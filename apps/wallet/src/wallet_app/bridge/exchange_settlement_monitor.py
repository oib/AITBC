"""Exchange settlement monitor (ETH-8 phase 3, wallet side).

The authoritative settlement machine for AIT/ETH exchange trades. It reads
``exchange.db`` ``mode=ro`` only — the exchange service is the single writer
there, and every state change this monitor needs is posted through the one
loopback endpoint ``POST /api/internal/exchange-settlement`` (API-key
authenticated, raw-peer loopback enforced server-side). The ledger it owns
is ``exchange_settlements`` in ``bridge_deposits.db``: one row per trade
(``UNIQUE(kind, ref_id)``), forward-only, and the exchange-side mirror only
ever follows it — a mirror 409 means the mirror missed intermediate states,
which the monitor replays in order; mirror failures never block the ledger.

Lanes, each inside its own try/except so one RPC's outage cannot stall the
others:

1. Escrow lock scan — sealed TRANSFERs to ``AIT_SELL_ESCROW`` whose
   ``payload.sell_quote`` is an order id (``sellq_*`` belongs to the ETH-7
   sell lane) are posted as ``order_funded``. Locks on orders that cannot
   take them (unknown, already funded by another tx, closed, non-SELL —
   #3370) get an ``order_refund`` settlement row that sweeps the lock back
   to its sender.
2. Prepay scan — ``eth_deposits`` rows at status ``exchange_prepay``,
   written by the deposit monitor when an inbound ETH transfer carries an
   ``EXCHANGE_DEPOSIT:<addr>`` input tag, are posted as ``prepaid_credit``;
   a 409 (unregistered node) is recorded 'unattributable' and a 400
   'rejected', both for operator handling.
3. Backing watch — open orders past ``expiry_height`` get
   ``order_backing_expired``; closed BUY orders still holding an open
   debit get ``debit_refund``. Expired/cancelled funded SELL orders get an
   ``order_refund`` row returning the lock remainder (locked − all trade
   draws — every trade consumes its full amount+fee from the lock).
4. Trade driver — exchange trades with a non-terminal ``settlement_state``
   get a ``kind='trade'`` ledger row and are driven
   locked→releasing→released→settling→settled (ETH release to the seller's
   payout address via the wdm machinery; the escrow sweep splits
   ``amount → buyer`` then ``fee → treasury`` as two serialized legs) or
   →refund_pending→refunding→refunded (only on a *proven* unsent ETH
   release — the seller's lock then returns to the seller and the mirror
   releases the buyer's committed ETH).

Serialization: escrow sweeps share one nonce space with sell locks — the
in-flight check unions ``bridge_sell_locks`` and ``exchange_settlements``.
ETH releases draw on the shared bridge float — ``_pending_eth_reserve``
carries this lane as its third term.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.constants import DATA_DIR
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import units_to_ait

from . import bridge_withdraw_monitor as wdm
from . import sell_escrow_monitor as sellmon
from .bridge_db import (
    exchange_trade_ids_in_eth_reserve,
    find_order_refund_by_lock_tx_hash,
    get_escrow_inbox_pending,
    get_exchange_settlement,
    get_open_exchange_settlements,
    get_sell_lock_by_ait_tx_hash,
    init_db,
    insert_exchange_settlement,
    insert_monitor_mark,
    insert_order_refund_with_lock_mark,
    mark_escrow_inbox_done,
    record_escrow_inbox_attempt,
    monitor_mark,
    monitor_marks_with_prefix,
)
from .exchange_settlement_driver import (
    _FEE_AIT as _FEE_AIT,
    _MIRROR_FORWARD as _MIRROR_FORWARD,
    _NEXT_REFUND as _NEXT_REFUND,
    _NEXT_SETTLE as _NEXT_SETTLE,
    _NO_PAYOUT_LOG_SECONDS as _NO_PAYOUT_LOG_SECONDS,
    _REFUND_TARGETS as _REFUND_TARGETS,
    _REVIEW_PARENTS as _REVIEW_PARENTS,
    _TRADE_STATUS_HANDLERS as _TRADE_STATUS_HANDLERS,
    _ensure_trade_rows as _ensure_trade_rows,
    _escrow_sweep as _escrow_sweep,
    _expected_sweep as _expected_sweep,
    _find_escrow_outflow as _find_escrow_outflow,
    _handle_inflight as _handle_inflight,
    _handle_locked as _handle_locked,
    _handle_released as _handle_released,
    _handle_sealed_sweep as _handle_sealed_sweep,
    _inflight_sweep as _inflight_sweep,
    _log_no_payout as _log_no_payout,
    _mirror_pass as _mirror_pass,
    _mirror_path as _mirror_path,
    _mirror_trade_state as _mirror_trade_state,
    _no_payout_last_log as _no_payout_last_log,
    _process_settlement as _process_settlement,
    _release_eth_for_settlement as _release_eth_for_settlement,
    _resolve_release_failure as _resolve_release_failure,
    _resolve_sweep as _resolve_sweep,
    _set_status_and_mirror as _set_status_and_mirror,
    _start_refund as _start_refund,
    _sweep_fee_ait as _sweep_fee_ait,
    _update_with_retry as _update_with_retry,
    _verify_settlement_release_outcome as _verify_settlement_release_outcome,
)

logger = get_logger(__name__)

_db_initialized = False
_exchange_polling_enabled: bool = True

# Exchange ticks are 1e8 per AIT; chain units are 3.6e7 per AIT. Lock values
# arrive in chain units — the conversion floors (a lock can never be credited
# more cover than it actually carries).
_TICKS_PER_UNIT = 100_000_000
_UNITS_PER_AIT = 36_000_000

_TERMINAL_STATUSES = frozenset({"settled", "refunded", "failed"})


@dataclass(frozen=True)
class ExchangeCfg:
    """Exchange-side config for the settlement monitor. ``escrow`` reuses the
    sell monitor's validated escrow block — same account, same custody."""

    escrow: sellmon.SellConfig
    exchange_url: str
    api_key: str
    exchange_db_path: str
    poll_interval: int
    max_eth_per_tx: Decimal
    max_eth_per_day: Decimal
    release_deadline_seconds: int
    seal_depth: int
    min_reserve_eth: Decimal
    max_payout_fraction: Decimal


def _exchange_db_path() -> str:
    """The exchange.db path — same env/default resolution as the exchange
    service, but the monitor only ever opens it ``mode=ro``."""
    raw = os.getenv("EXCHANGE_DATABASE_URL", f"sqlite:///{DATA_DIR}/data/exchange/exchange.db")
    if raw.startswith("sqlite:"):
        raw = raw[len("sqlite:") :]
    while raw.startswith("/"):
        raw = raw[1:]
    return "/" + raw


def _exchange_config() -> ExchangeCfg:
    # #3048: prefer the dedicated internal credential — the exchange's
    # settlement endpoint accepts EXCHANGE_INTERNAL_API_KEY and, once it is
    # provisioned there, stops accepting the broader EXCHANGE_API_KEY. Send
    # the narrow key whenever the operator has configured it.
    api_key = os.getenv("EXCHANGE_INTERNAL_API_KEY") or os.getenv("EXCHANGE_API_KEY", "")
    if not api_key:
        raise ValueError(
            "EXCHANGE_INTERNAL_API_KEY or EXCHANGE_API_KEY not configured — the settlement endpoint cannot authenticate"
        )
    return ExchangeCfg(
        escrow=sellmon._sell_config(),
        exchange_url=os.getenv("EXCHANGE_INTERNAL_URL", "http://127.0.0.1:8106").rstrip("/"),
        api_key=api_key,
        exchange_db_path=_exchange_db_path(),
        poll_interval=sellmon._positive_int_env("EXCHANGE_SETTLEMENT_POLL_INTERVAL", "30"),
        max_eth_per_tx=sellmon._decimal_env("EXCHANGE_SETTLEMENT_MAX_ETH_PER_TX", "0.05"),
        max_eth_per_day=sellmon._decimal_env("EXCHANGE_SETTLEMENT_MAX_ETH_PER_DAY", "0.5"),
        # #3368: pre-release rows older than this refund instead of parking
        # forever — the sell lane's SELL_RELEASE_DEADLINE equivalent.
        release_deadline_seconds=sellmon._positive_int_env("EXCHANGE_SETTLEMENT_RELEASE_DEADLINE", "3600"),
        # #2895: same positivity gate as the sell lane — 0/negative
        # silently disabled the canonical-depth recheck.
        seal_depth=sellmon._positive_int_env("EXCHANGE_SETTLEMENT_SEAL_DEPTH", os.getenv("BRIDGE_CONFIRMATIONS", "3")),
        min_reserve_eth=sellmon._decimal_env("ETH_WITHDRAW_MIN_RESERVE", "0.005"),
        # #3357: same 0 < f <= 1 bound the sell lane enforces — one env
        # var, one rule.
        max_payout_fraction=sellmon._payout_fraction_env(),
    )


def exchange_feature_enabled() -> bool:
    """Master switch: BRIDGE_ENABLED + EXCHANGE_SETTLEMENT_ENABLED."""
    return wdm.BRIDGE_ENABLED and os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() == "true"


def exchange_config_status() -> tuple[bool, str]:
    if not exchange_feature_enabled():
        return (False, "exchange settlement disabled")
    try:
        _exchange_config()
    except ValueError as e:
        return (False, str(e))
    if not wdm.release_lane_role_allows():
        return (False, "BLOCKCHAIN_MODE is not 'hub' — release lanes are hub-only (#3336)")
    return (True, "")


def _ensure_db() -> None:
    global _db_initialized
    if not _db_initialized:
        init_db()
        _db_initialized = True


# ---------------------------------------------------------------------------
# exchange.db read-only access + the single write path (loopback endpoint)
# ---------------------------------------------------------------------------


def _ro_connect(cfg: ExchangeCfg) -> sqlite3.Connection:
    """Read-only connection to exchange.db. The exchange service owns every
    write; this monitor's only write path is the loopback endpoint."""
    conn = sqlite3.connect(f"file:{cfg.exchange_db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _ro_one(cfg: ExchangeCfg, sql: str, params: tuple = ()) -> sqlite3.Row | None:
    conn = _ro_connect(cfg)
    try:
        row = conn.execute(sql, params).fetchone()
        return row if isinstance(row, sqlite3.Row) else None
    finally:
        conn.close()


def _ro_all(cfg: ExchangeCfg, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = _ro_connect(cfg)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def exchange_prepaid_float_liability() -> Decimal:
    """ETH still owed to exchange users and physically sitting in the shared
    bridge float — the reserve term ``_pending_eth_reserve`` must see
    (#3045/AUDIT-EXCHANGE-FLOAT-RESERVE-1).

    ``prepaid_deposits`` is user money that arrived in the float and only
    leaves via trade settlements. ``prepaid_debits.committed_eth`` is
    cumulative matched-not-refunded trade cost: settled trades already paid
    out (committed deliberately stays — the ETH is gone) and in-flight
    trades are covered by the ``exchange_settlements`` reserve rows. So the
    *additional* float liability is deposits minus committed — the
    uncommitted prepaid that can back new orders at any moment, including
    spendable balance never yet debited to an order.

    Read ``mode=ro`` like every other exchange.db access here. A missing
    database is zero liability only while the exchange lane is disabled —
    with ``EXCHANGE_SETTLEMENT_ENABLED`` on, a missing file means the
    reserve cannot see custodied prepaid and fails closed (#3377).

    #3072: a read failure must NOT coerce to zero — the reserve is the
    float gate, and a fault that hides custodied liabilities converts an
    operational incident into a custody shortfall. Errors propagate to
    ``_pending_eth_reserve``, which classifies them as unknown and fails
    the payout lanes closed. (A missing prepaid table inside an existing
    exchange.db is likewise unknown — schema mismatch mid-deploy is a
    fault condition, not an unprovisioned node.)
    """
    path = _exchange_db_path()
    # #3086: os.path.exists cannot discriminate — it swallows PermissionError
    # on the file or any parent directory and reports False, which would
    # misclassify permission drift (a fault this fix targets) as
    # unprovisioned-zero and let payouts proceed blind. Probe with a real
    # open instead: FileNotFoundError is the only legitimate zero; every
    # other OSError propagates so _pending_eth_reserve classifies the read
    # as unknown and fails the payout lanes closed.
    try:
        probe_fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return _missing_exchange_db_liability(path)
    else:
        os.close(probe_fd)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        deposits = Decimal("0")
        for (amount,) in conn.execute("SELECT amount_eth FROM prepaid_deposits"):
            deposits += Decimal(str(amount))
        committed = Decimal("0")
        for (amount,) in conn.execute("SELECT COALESCE(committed_eth, '0') FROM prepaid_debits"):
            committed += Decimal(str(amount))
    finally:
        conn.close()
    return max(Decimal("0"), deposits - committed)


def exchange_committed_unsettled_eth(exclude_trade_id: int | None = None) -> Decimal:
    """Buyer ETH still committed to matched trades that have not settled
    or been refunded — the exchange-side reserve term #3367 adds to
    ``_pending_eth_reserve``.

    ``exchange_settlements`` rows only exist once ``_ensure_trade_rows``
    can derive them — a seller with no payout address, an unlinked trade,
    or the match-to-row window leaves committed buyer ETH invisible to
    the row-based reserve, and refund-lane rows sit outside the reserve
    statuses while ``prepaid_debits.committed_eth`` still holds the cost.
    ``trades.total`` for every non-terminal ``settlement_state`` is the
    authoritative committed-but-unsettled amount: 'settled' paid the ETH
    out, while 'refunded' and the #3366 operator-write-off 'failed' state
    release the debit; every other state is still owed to seller or buyer
    and must stay reserved against withdrawals and sell releases.

    Trades already covered by a reserve-status settlement row are skipped
    (``exchange_trade_ids_in_eth_reserve``) so the same ETH is not
    reserved twice; ``exclude_trade_id`` lets a release pass discount the
    trade it is about to pay — same #2894 rationale as
    ``exclude_settlement``.

    Read ``mode=ro`` with the same probe/error contract as
    ``exchange_prepaid_float_liability`` — including the #3377 missing-db
    rule: zero liability only while the exchange lane is disabled,
    fail-closed via ``ReserveUnknownError`` when it is enabled."""
    path = _exchange_db_path()
    try:
        probe_fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return _missing_exchange_db_liability(path)
    else:
        os.close(probe_fd)
    covered = exchange_trade_ids_in_eth_reserve()
    if exclude_trade_id is not None:
        covered = covered | {exclude_trade_id}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        total = Decimal("0")
        for trade_id, amount in conn.execute(
            "SELECT id, total FROM trades WHERE settlement_state IS NOT NULL "
            "AND settlement_state NOT IN ('settled', 'refunded', 'failed')"
        ):
            if int(trade_id) in covered:
                continue
            total += Decimal(str(amount))
    finally:
        conn.close()
    return total


_exchange_db_unprovisioned_logged = False


def _missing_exchange_db_liability(path: str) -> Decimal:
    """#3377: a missing exchange.db is zero liability ONLY while the
    exchange lane is off. With ``EXCHANGE_SETTLEMENT_ENABLED`` on, the
    lane is live and the file must exist — a miss means the wallet's
    ``EXCHANGE_DATABASE_URL`` (in the dedicated ``aitbc-wallet.env``)
    diverged from the exchange service's ``aitbc-exchange.env``, so the
    prepaid liability is UNKNOWN and the reserve fails closed via
    ``ReserveUnknownError``. The unprovisioned case is logged once per
    process — ``_pending_eth_reserve`` evaluates this on every payout
    check."""
    global _exchange_db_unprovisioned_logged
    if exchange_feature_enabled():
        raise wdm.ReserveUnknownError(
            f"exchange settlement lane enabled but exchange.db missing at {path} — prepaid liability unknown"
        )
    if not _exchange_db_unprovisioned_logged:
        _exchange_db_unprovisioned_logged = True
        logger.warning(
            "exchange.db not found at %s and the exchange settlement lane is disabled — prepaid liability treated as zero",
            path,
        )
    return Decimal("0")


async def _post_event(cfg: ExchangeCfg, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST one settlement event to the internal endpoint. Returns
    (status, body); transport errors propagate — the caller decides."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{cfg.exchange_url}/api/internal/exchange-settlement",
            json=payload,
            headers={"X-Api-Key": cfg.api_key},
        )
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return resp.status_code, body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Lane 1 — escrow order-lock scan
# ---------------------------------------------------------------------------


def _exchange_order_id(payload_value: Any) -> int | None:
    """The exchange order id in ``payload.sell_quote`` — delegated to the
    shared arbitration rule ``sell_escrow_monitor.exchange_order_id``
    (#3050). The sell lane's exclusion uses the same predicate, so a lock
    can never be claimed by both lanes or by neither.

    #2892: order ids are positive (sqlite rowids from 1) — a JSON int
    ``-N`` used to pass verbatim, and ``_ensure_order_refund`` keys
    non-remainder refunds on ``-order_id``, so ``sell_quote=-N`` produced
    ref_id ``+N`` and squatted order N's remainder-refund slot. Reject
    non-positive ids at the boundary."""
    return sellmon.exchange_order_id(payload_value)


_HEX_CHARS = frozenset("0123456789abcdef")


def _norm_tx_hash(value: Any) -> str:
    """Lower-case, 0x-less chain hash for equality checks — the RPC spells
    one hash with either case or prefix across endpoints, so comparisons
    normalize both sides rather than trusting the wire spelling."""
    h = str(value or "").strip().lower()
    return h[2:] if h.startswith("0x") else h


def _lock_refund_ref_id(tx_hash: str) -> int | None:
    """ref_id for an owner-sender inbound refund whose ``−order_id`` slot is
    already held: a deterministic negative derived from the lock hash and
    bounded below −2**59. Order ids are small positives, so the range can
    never collide with a ``+order_id`` remainder refund, a ``−order_id``
    inbound refund, or a trade id — and a re-scan derives the same id, so
    the UNIQUE pair dedupes instead of writing a second row. Fails closed:
    an empty or non-hex hash returns None, and the caller treats that like
    a held slot (duplicate → operator review)."""
    normalized = _norm_tx_hash(tx_hash)
    if not normalized or any(c not in _HEX_CHARS for c in normalized):
        return None
    return -(int(normalized[:15], 16) | (1 << 59))


def _units_to_ticks(units: int) -> int:
    """Chain units -> exchange ticks, floored — a lock's recorded cover can
    never exceed what was actually sent."""
    return (units * _TICKS_PER_UNIT) // _UNITS_PER_AIT


async def _scan_order_locks(cfg: ExchangeCfg, head: int | None) -> dict[str, int]:
    """Post ``order_funded`` for fresh escrow locks bound to orders; create
    ``order_refund`` rows for locks an order cannot take. Every processed
    lock tx is marked so the bounded re-check window stays cheap — including a
    lock at/below the refund sweep fee (``below_fee``): the mark is terminal,
    logged once at WARNING and left for operator review rather than re-evaluated
    every poll.

    #5019: handling consumes the durable scan inbox, not the volatile
    window — a lock left unmarked for retry (seal depth, endpoint refusal,
    a handler exception) is retried from its inbox row even after 2,000+
    newer transfers push it out of the re-check window, and a lock this
    lane never saw because the shared cursor moved on another lane's poll
    is still consumed."""
    await sellmon._fetch_transfers_scan(cfg.escrow.escrow_address)
    stats = {"scanned": 0, "funded": 0, "refunds": 0, "http_refused": 0}
    sellmon.alert_escrow_inbox_backlog("exchange")
    for tx in get_escrow_inbox_pending("exchange"):
        tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
        if tx_hash:
            # before handling — a crash-poison row must still back off
            record_escrow_inbox_attempt("exchange", tx_hash)
        done = await _scan_order_lock_tx(cfg, tx, head, stats)
        if done and tx_hash:
            mark_escrow_inbox_done("exchange", tx_hash)
    return stats


async def _scan_order_lock_tx(cfg: ExchangeCfg, tx: dict[str, Any], head: int | None, stats: dict[str, int]) -> bool:
    """Classify and ledger one escrow-touching tx for the order-lock scan —
    per-row containment: one bad tx must not strand the scan tail behind
    the cursor. Returns whether this lane is DONE with the row (#5019):
    every content-deterministic classification is terminal for the lane,
    while a refused (``outcome is None``) or failed handling leaves the
    inbox row pending for the next poll."""
    try:
        recipient = tx.get("recipient") or tx.get("to") or ""
        if recipient.lower() != cfg.escrow.escrow_address.lower():
            return True
        if not wdm.tx_sealed_confirmed(tx):
            return True  # the inbox only stores sealed-confirmed rows; unreachable in practice
        payload = tx.get("payload") or {}
        order_id = _exchange_order_id(payload.get("sell_quote"))
        if order_id is None:
            return True  # not this lane's lock — content-deterministic
        tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
        if not tx_hash:
            return True
        # #3343: first durable claim wins. If the sell lane already ledgered
        # this lock (claimed while EXCHANGE_SETTLEMENT_ENABLED was off), the
        # exchange lane must not fund or refund it — that would spend the
        # same escrowed AIT twice.
        if get_sell_lock_by_ait_tx_hash(tx_hash) is not None:
            return True
        stats["scanned"] += 1
        if monitor_mark(f"lock:{tx_hash}") is not None:
            return True
        sender = tx.get("sender") or tx.get("from") or ""
        order = _ro_one(
            cfg,
            "SELECT status, funded_state, backing_tx_hash, user_address, order_type FROM orders WHERE id = ?",
            (order_id,),
        )
        try:
            outcome = await _order_lock_outcome(cfg, order, tx, order_id, sender, tx_hash, head, stats)
        # unmarked item retried next poll — a failed lock must not kill the lane
        except Exception as e:  # noqa: BLE001
            logger.error("order-lock handling failed for %s on order %s: %s", tx_hash, order_id, e)
            return False  # unmarked — retried next poll
        if outcome is None:
            # Refused locks retry next poll. below_fee marks like every
            # other terminal outcome — a permanent dust lock must not be
            # re-evaluated forever (CLEAN-1); the mark keeps it visible
            # for operator review instead of silently stranding it.
            return False
        insert_monitor_mark(f"lock:{tx_hash}", detail=sender, outcome=outcome)
        return True
    # row containment — one bad tx must not strand the scan tail behind the cursor
    except Exception as e:  # noqa: BLE001
        logger.error("Order-lock scan failed on tx %s: %s", tx.get("tx_hash") or tx.get("hash"), e)
        return False


async def _lock_refund(
    cfg: ExchangeCfg,
    order_id: int,
    sender: str,
    lock_ait: Decimal,
    tx_hash: str,
    stats: dict[str, int],
    *,
    owner_lock: bool = False,
) -> str:
    """order_refund for a lock the order can't take; counts the row."""
    if lock_ait <= _sweep_fee_ait():
        # Same caller-side bound _refund_stranded_locks applies to the lock
        # remainder: a lock worth less than its refund sweep stays in escrow
        # rather than draining the shared float each cycle. One check here
        # covers both inserts in _ensure_order_refund (-order_id and the
        # owner fallback), because it runs before either is attempted.
        # The "below_fee" outcome marks the lock — terminal, not retried
        # (CLEAN-1; an endless re-eval silently stranded the escrowed AIT).
        logger.warning(
            "Order %s inbound lock %s of %s AIT is at/below the %s AIT refund sweep fee — no order_refund; operator review",
            order_id,
            tx_hash,
            lock_ait,
            _sweep_fee_ait(),
        )
        return "below_fee"
    outcome = await _ensure_order_refund(
        cfg, order_id, sender, lock_ait, tx_hash, remainder=False, owner_lock=owner_lock, lock_mark=True
    )
    if outcome == "refunding":
        stats["refunds"] += 1
    return outcome


async def _order_lock_outcome(
    cfg: ExchangeCfg,
    order: Any,
    tx: dict[str, Any],
    order_id: int,
    sender: str,
    tx_hash: str,
    head: int | None,
    stats: dict[str, int],
) -> str | None:
    """The monitor-mark outcome for one escrow-bound lock tx — None when the
    endpoint refused non-terminally and the lock must stay unmarked."""
    lock_ait = units_to_ait(int(tx.get("value", 0) or 0))
    # #2888: same seal-depth discipline as the sell lane — a depth-0 lock can
    # still reorg out, and funding or refunding it now spends against AIT
    # that may never stay sealed. Unmarked → retried once deep enough (or
    # once the head probe recovers).
    lock_height = tx.get("block_height")
    if head is None or lock_height is None or head - int(lock_height) < cfg.seal_depth:
        return None
    if order is None:
        return await _lock_refund(cfg, order_id, sender, lock_ait, tx_hash, stats)
    if _norm_tx_hash(order["backing_tx_hash"]) == _norm_tx_hash(tx_hash):
        return "recorded"
    owner_lock = _sender_owns_order(sender, order["user_address"])
    # #3370: order_funded only ever applies to SELL orders — a lock naming
    # the owner's own open, unfunded BUY order passes every local check but
    # the exchange answers a deterministic 400 forever. Non-SELL orders go
    # straight to the lock-refund path; the AIT returns to its sender
    # instead of being re-posted every poll.
    if order["status"] == "open" and order["funded_state"] == "unfunded" and owner_lock and order["order_type"] == "SELL":
        event: dict[str, Any] = {
            "event": "order_funded",
            "order_id": order_id,
            "locked_ticks": _units_to_ticks(int(tx.get("value") or 0)),
            "backing_tx_hash": tx_hash,
        }
        if head is not None:
            event["head"] = head
        status_code, body = await _post_event(cfg, event)
        if status_code == 200:
            stats["funded"] += 1
            return "funded"
        if status_code in (400, 404, 409):
            # Order gone, lock can't cover it, or a deterministic refusal
            # (e.g. "order_funded applies to SELL orders" — #3370) — the
            # answer cannot change on retry, so the AIT goes back.
            return await _lock_refund(cfg, order_id, sender, lock_ait, tx_hash, stats, owner_lock=True)
        # Any other refusal (5xx, 401/403, the flag-off 503) is transient or a
        # misconfiguration — marking it would drop the lock from the scan
        # forever and strand escrowed AIT with no refund row. Warn once per
        # poll and count it so a persistent refusal stays visible.
        stats["http_refused"] += 1
        logger.warning(
            "order_funded for lock %s on order %s refused with %s — left unmarked, retried next poll: %s",
            tx_hash,
            order_id,
            status_code,
            body,
        )
        return None
    return await _lock_refund(cfg, order_id, sender, lock_ait, tx_hash, stats, owner_lock=owner_lock)


def _sender_owns_order(sender: str, user_address: Any) -> bool:
    """A lock funds only its owner's order — a lock sent by anyone else is a
    stray and gets refunded to its sender, never credited as order backing."""
    try:
        return canonical_address(sender, strict=True) == canonical_address(str(user_address or ""), strict=True)
    except (TypeError, ValueError):
        return False


async def _ensure_order_refund(
    cfg: ExchangeCfg,
    order_id: int,
    sender: str,
    amount_ait: Decimal,
    tx_hash: str,
    *,
    remainder: bool,
    owner_lock: bool = False,
    lock_mark: bool = False,
) -> str:
    """Create the order_refund row returning this lock to its sender.

    ref_id convention under UNIQUE(kind,ref_id): ``remainder=True`` — the
    order's own lock-remainder refund — keys on ``+order_id`` (one per order);
    ``remainder=False`` — a refund for an *inbound* lock the order could not
    take — keys on ``-order_id``, so a stranger's dust lock can never squat
    the row the owner's remainder refund needs. A stranger's second and later
    dust locks stay a logged duplicate — the one-refund-per-order bound keeps
    a dust spammer from draining the escrow's sweep-fee float.

    Squat residual (ETH-JOIN-2): when the ``-order_id`` slot is already held,
    an *owner*-sender lock (same sender check as crediting) still gets its
    refund — the row falls back to a lock-hash-derived ref_id below −2**59,
    disjoint from every order/trade id and deterministic per lock, so a
    re-scan dedupes onto it. A stranger's lock never gets the fallback.

    #3364: one refund per lock, whatever ref_id slot it took — a second
    order_refund row anchored on the same normalized ``lock_tx_hash``
    would be refunded alongside the first (the mark-failure rescan path).
    And when ``lock_mark`` is set the ``lock:<hash>`` dedupe mark commits
    in the SAME transaction as the refund row, so a failed mark write can
    never reopen the insert window."""
    if not sender:
        logger.error("Lock %s on order %s has no sender — cannot refund", tx_hash, order_id)
        _park_stranded_lock_refund(order_id, "", amount_ait, tx_hash, "lock tx carried no sender")
        return "no_sender"
    if find_order_refund_by_lock_tx_hash(tx_hash) is not None:
        return "duplicate"

    def _insert(ref_id: int) -> str | None:
        if lock_mark:
            return insert_order_refund_with_lock_mark(
                ref_id,
                seller_address=canonical_address(sender),
                amount_ait=amount_ait,
                fee_ait=Decimal(0),
                lock_tx_hash=tx_hash,
                mark=f"lock:{tx_hash}",
                mark_detail=sender,
            )
        return insert_exchange_settlement(
            "order_refund",
            ref_id,
            seller_address=canonical_address(sender),
            amount_ait=amount_ait,
            fee_ait=Decimal(0),
            lock_tx_hash=tx_hash,
        )

    ref_id = order_id if remainder else -order_id
    row_id = _insert(ref_id)
    lock_keyed = False
    if row_id is None and not remainder and owner_lock:
        lock_ref = _lock_refund_ref_id(tx_hash)
        if lock_ref is None:
            logger.error(
                "Order %s owner lock %r: tx hash is empty or not hex — cannot derive a lock-keyed refund ref_id; operator refund needed",
                order_id,
                tx_hash,
            )
            return "duplicate"
        ref_id = lock_ref
        row_id = _insert(ref_id)
        lock_keyed = row_id is not None
    if row_id is None:
        logger.error(
            "Order %s has a second stray lock %s — no free order_refund ref_id; operator refund needed for this lock",
            order_id,
            tx_hash,
        )
        _park_stranded_lock_refund(order_id, sender, amount_ait, tx_hash, "order_refund ref_id slots held")
        return "duplicate"
    logger.warning(
        "Order %s cannot take lock %s (%s AIT from %s) — order_refund %s created%s",
        order_id,
        tx_hash,
        amount_ait,
        sender,
        row_id,
        f" (lock-keyed ref_id {ref_id} — -order_id slot held)" if lock_keyed else "",
    )
    return "refunding"


def _park_stranded_lock_refund(
    order_id: int,
    sender: str,
    amount_ait: Decimal,
    tx_hash: str,
    reason: str,
) -> None:
    """Leave an operator-visible parked row for an inbound lock that could
    not get an ``order_refund`` row (#2897).

    The monitor mark alone made the stranded AIT invisible — one error
    log, then silence forever, with no ledger row for the operator
    worklists. The parked row keys on the same lock-derived ref_id the
    owner fallback uses, so re-parking the same lock dedupes via the
    UNIQUE pair; ``needs_review_sweep`` is terminal for the driver
    (``_process_settlement`` returns immediately — no auto-spend) but
    stays in the open worklist. ``seller_address`` stays empty when the
    tx carried no usable sender — the operator resolves the refund target
    from the chain record. #3374: the row is inserted directly at
    ``needs_review_sweep`` in one statement — the old insert-'locked' +
    second unguarded update left a window where the same poll's drain
    could auto-refund a row meant for operator review."""
    lock_ref = _lock_refund_ref_id(tx_hash)
    if lock_ref is None:
        logger.error(
            "Order %s stranded lock %s: tx hash %r is not hex — cannot park an operator row; manual handling required",
            order_id,
            tx_hash,
            tx_hash,
        )
        return
    try:
        refund_to = canonical_address(sender) if sender else None
    except (TypeError, ValueError):
        refund_to = None
    sid = insert_exchange_settlement(
        "order_refund",
        lock_ref,
        seller_address=refund_to,
        amount_ait=amount_ait,
        fee_ait=Decimal(0),
        lock_tx_hash=tx_hash,
        status="needs_review_sweep",
        error=f"inbound lock could not take an order_refund row ({reason}) — operator refund needed",
    )
    if sid is None:
        return  # already parked — the UNIQUE pair deduped the re-scan
    logger.error(
        "Order %s stranded lock %s (%s AIT) parked as settlement %s for operator refund — %s",
        order_id,
        tx_hash,
        amount_ait,
        sid,
        reason,
    )


# ---------------------------------------------------------------------------
# Lane 2 — prepaid deposit scan
# ---------------------------------------------------------------------------


async def _scan_prepay_credits(cfg: ExchangeCfg, head: int | None) -> dict[str, int]:
    """Post ``prepaid_credit`` for exchange-prepay deposits. The
    ``exchange_monitor_marks`` table dedupes per tx hash: a 409 for a
    node with no ``node_registry`` row is recorded 'unattributable' and
    a 400 'rejected' (deterministic refusal — bad tag text can never
    credit), so neither retries forever; a 409 for a seeded/suspended
    node stays unmarked and retries (#3369), and 401/5xx stay unmarked
    for the next poll.

    ``head`` is this poll's already-fetched chain height, stamped on the
    event like ``order_funded`` does (#3047): the exchange fails closed
    when it cannot resolve a trustworthy head, so carrying ours keeps the
    credit flowing through a node-side RPC blip. ``head=None`` still
    posts — the endpoint falls back to its own probe and 503s (unmarked,
    retried) only when BOTH sides are blind."""
    conn_rows = _bridge_db_prepay_rows()
    stats = {"scanned": 0, "credited": 0, "unattributable": 0, "rejected": 0, "ineligible": 0, "unclaimed": 0}
    for deposit_id, tx_hash, node_address, amount_eth in conn_rows:
        stats["scanned"] += 1
        # #5020: claim the row BEFORE anything is posted. The claim is the
        # single ordering token against prepay-refund — its CAS only lands
        # on exactly 'exchange_prepay', so a row the scan holds can never
        # be refund-marked while a credit is in flight or ambiguous. A
        # failed claim means the refund (or a terminal write) already owns
        # the row: never post it.
        if not _claim_prepay_deposit(deposit_id):
            stats["unclaimed"] += 1
            logger.warning(
                "Exchange deposit %s left the prepay vocabulary before the scan could claim it — not posting", tx_hash
            )
            continue
        if not node_address:
            # Tag carried no address at all — nothing to credit ever. Never
            # posted, so the claim releases clean (refunding stays safe).
            # Release BEFORE the mark (#5152): a fault after the mark but
            # before the release wedges the row posting-and-marked forever;
            # release-first degrades every fault position to a converging
            # retry instead.
            _release_prepay_claim(deposit_id)
            insert_monitor_mark(f"credit:{tx_hash}", detail="", outcome="malformed_tag")
            logger.error("Exchange deposit %s carries an empty EXCHANGE_DEPOSIT tag — operator handling required", tx_hash)
            continue
        event: dict[str, Any] = {
            "event": "prepaid_credit",
            "node_address": node_address,
            "amount_eth": amount_eth,
            "eth_tx_hash": tx_hash,
        }
        if head is not None:
            event["head"] = head
        try:
            status_code, body = await _post_event(cfg, event)
        # Transport failure is AMBIGUOUS — the endpoint commits before it
        # responds, so the credit may exist. The claim is NOT released: the
        # row stays in the posting status, retried next poll (reposting is
        # idempotent server-side) and never refundable (#5020).
        except Exception as e:  # noqa: BLE001
            logger.error("prepaid_credit post failed for %s: %s", tx_hash, e)
            continue
        if status_code == 200:
            # Release BEFORE the mark (#5152) — the release here is itself
            # the terminal write (exchange_credited), so a fault after it
            # leaves the row correct-terminal and merely missing the mark,
            # where mark-first would wedge the row posting-and-marked with
            # the scan never revisiting.
            _release_prepay_claim(deposit_id, credited=True)
            insert_monitor_mark(f"credit:{tx_hash}", detail=node_address, outcome="credited")
            stats["credited"] += 1
        elif status_code == 409:
            # #3369: the endpoint 409s for EVERY non-'registered' node —
            # 'seeded' and 'suspended' are temporarily ineligible, not
            # unattributable. Only a missing registry row is terminal;
            # anything else stays unmarked so the next poll retries (and
            # the admin prepay-refund verb remains the deliberate out).
            registry = _node_registry_status(cfg, node_address)
            # #5020: any HTTP response is a clean refusal — the endpoint's
            # transaction rolls back pre-commit, so no credit can exist and
            # the claim releases (the row stays refundable / retryable).
            _release_prepay_claim(deposit_id)
            if registry is None:
                # Unregistered node — operator resolves the deposit deliberately.
                insert_monitor_mark(f"credit:{tx_hash}", detail=node_address, outcome="unattributable")
                stats["unattributable"] += 1
                logger.error(
                    "Exchange deposit %s (%s ETH) is unattributable — node %s is not registered; operator handling required",
                    tx_hash,
                    amount_eth,
                    node_address,
                )
            else:
                stats["ineligible"] += 1
                logger.warning(
                    "Exchange deposit %s (%s ETH) refused 409 — node %s registry status %s; left unmarked, retried next poll",
                    tx_hash,
                    amount_eth,
                    node_address,
                    registry,
                )
        elif status_code == 400:
            # Deterministic refusal (malformed address hex etc.) — retrying
            # can never credit, so mark it and leave the money for an
            # operator refund instead of spamming the endpoint. Release
            # BEFORE the mark (#5152): mark-first meant a failed second
            # write wedged the row at exchange_prepay_posting WITH the
            # terminal mark — scan-invisible, unrefundable, unredrivable.
            # Release-first degrades both fault positions to converging
            # retries (posting-unmarked is reclaimed; prepay-unmarked is
            # reposted and refused again).
            _release_prepay_claim(deposit_id)
            insert_monitor_mark(f"credit:{tx_hash}", detail=node_address, outcome="rejected")
            stats["rejected"] += 1
            logger.error(
                "Exchange deposit %s (%s ETH) rejected by the endpoint — tag '%s' is not a valid address; operator handling required",
                tx_hash,
                amount_eth,
                node_address,
            )
        else:
            # 401/403/5xx — an HTTP response is a clean refusal (rolled
            # back server-side): retryable next poll, left unmarked, claim
            # released so the operator refund stays available (#5020).
            _release_prepay_claim(deposit_id)
            logger.error("prepaid_credit for %s refused with %s: %s", tx_hash, status_code, body)
    return stats


def _node_registry_status(cfg: ExchangeCfg, node_address: str) -> str | None:
    """``node_registry.status`` for the tag address — None when no registry
    row exists (or the address cannot canonicalize), the status string
    otherwise, and ``"unreadable"`` when the exchange.db read fails so the
    caller never terminal-marks on an unreadable registry (#3369)."""
    try:
        node = canonical_address(node_address, strict=True)
    except (TypeError, ValueError):
        return None
    try:
        row = _ro_one(cfg, "SELECT status FROM node_registry WHERE address = ?", (node,))
    # an unreadable registry must not terminal-mark a deposit
    except Exception as e:  # noqa: BLE001
        logger.error("node_registry read failed for %s: %s", node_address, e)
        return "unreadable"
    return None if row is None else str(row["status"])


def _bridge_db_prepay_rows() -> list[tuple[str, str, str, str]]:
    """(deposit_id, tx_hash, tag_address, amount_eth) for exchange-prepay
    deposits — 'exchange_prepay' rows plus 'exchange_prepay_posting' rows
    (#5020: a posting row at scan start is a STALE claim — the scan holding
    it crashed or the post failed transport-ambiguous; reposting is
    idempotent server-side, so the row is owed work) whose recipient
    carries the raw ``EXCHANGE_DEPOSIT:<addr>`` tag the buyer typed.
    Synchronous sqlite on our own ledger DB."""
    conn = _connect_bridge_db()
    try:
        # #3373: anti-join the monitor marks in SQL — a deposit whose
        # ``credit:<tx_hash>`` mark exists (credited/unattributable/
        # rejected/malformed_tag — every terminal outcome) is never
        # returned, so the per-poll scan touches only rows still owed a
        # decision instead of re-reading all history every 30s. Unmarked
        # rows (401/5xx/post failure) still come back for retry.
        rows = conn.execute(
            "SELECT d.id, d.tx_hash, d.recipient, d.amount_eth FROM eth_deposits d "
            "WHERE d.status IN ('exchange_prepay', 'exchange_prepay_posting') "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM exchange_monitor_marks m WHERE m.mark = 'credit:' || d.tx_hash"
            ")"
        ).fetchall()
    finally:
        conn.close()
    out: list[tuple[str, str, str, str]] = []
    for deposit_id, tx_hash, tag, amount_eth in rows:
        tag_text = str(tag or "")
        addr = tag_text.split(":", 1)[1].strip() if ":" in tag_text else ""
        out.append((str(deposit_id), str(tx_hash), addr, str(amount_eth)))
    return out


def _claim_prepay_deposit(deposit_id: str) -> bool:
    """#5020: the scan's claim on a deposit — CAS into the posting status
    BEFORE anything is posted. The claim is the single ordering token
    against prepay-refund: the refund's own CAS only lands on exactly
    'exchange_prepay', so a row the scan holds can never be refund-marked
    out from under an in-flight (or ambiguous) credit."""
    from . import bridge_db

    return bridge_db.update_deposit_status(
        deposit_id,
        "exchange_prepay_posting",
        expected_statuses={"exchange_prepay", "exchange_prepay_posting"},
    )


def _release_prepay_claim(deposit_id: str, *, credited: bool = False) -> None:
    """Release the scan's claim after the outcome is decided. A PROVEN
    credit goes terminal 'exchange_credited' — never back to
    'exchange_prepay', so a refund can never squeeze through the release
    window onto a deposit the exchange already holds. Clean outcomes
    (deterministic refusals, retryable non-credits) release back to
    'exchange_prepay': no credit can exist, so refunding stays safe.

    ORDERING INVARIANT (#5152): at every terminal-mark site the release
    write goes BEFORE the mark write — the 409 path's original shape. The
    two writes are not one transaction, so a stop or a failed write can
    land between them; release-first makes every fault position converge
    by itself (an unmarked posting row is reclaimed next poll, an
    unmarked prepay row is reposted and refused again), where mark-first
    wedges the row posting-AND-marked: scan-invisible through the mark
    exclusion and refused by both admin verbs — unrefundable except by
    editing the database."""
    from . import bridge_db

    target = "exchange_credited" if credited else "exchange_prepay"
    if not bridge_db.update_deposit_status(deposit_id, target, expected_statuses={"exchange_prepay_posting"}):
        logger.error("prepay claim release CAS failed for deposit %s — row no longer posting", deposit_id)


def _connect_bridge_db() -> sqlite3.Connection:
    from . import bridge_db

    return bridge_db._connect_db()


# ---------------------------------------------------------------------------
# Lane 3 — backing expiry / debit reconciliation / lock-remainder refunds
# ---------------------------------------------------------------------------


async def _expire_order_backings(cfg: ExchangeCfg, head: int | None, stats: dict[str, int]) -> None:
    """order_backing_expired events for open orders whose window lapsed."""
    if head is None:
        return
    for row in _ro_all(
        cfg,
        "SELECT id FROM orders WHERE status = 'open' AND funded_state != 'backing_expired' "
        "AND expiry_height IS NOT NULL AND expiry_height <= ?",
        (head,),
    ):
        try:
            # #3048: the endpoint now requires the caller-supplied head at/
            # past the order's expiry_height — send the same head this
            # sweep filtered on.
            status_code, _body = await _post_event(
                cfg, {"event": "order_backing_expired", "order_id": row["id"], "head": head}
            )
            if status_code == 200:
                stats["expired"] += 1
        # event post failure logged, poll continues
        except Exception as e:  # noqa: BLE001
            logger.error("order_backing_expired post failed for order %s: %s", row["id"], e)


async def _refund_stranded_debits(cfg: ExchangeCfg, stats: dict[str, int]) -> None:
    """debit_refund events for open prepaid debits on closed orders."""
    for row in _ro_all(
        cfg,
        "SELECT d.order_id AS order_id FROM prepaid_debits d JOIN orders o ON o.id = d.order_id "
        "WHERE d.state = 'open' AND o.status != 'open'",
    ):
        try:
            status_code, _body = await _post_event(cfg, {"event": "debit_refund", "order_id": row["order_id"]})
            if status_code == 200:
                stats["debits"] += 1
        # event post failure logged, poll continues
        except Exception as e:  # noqa: BLE001
            logger.error("debit_refund post failed for order %s: %s", row["order_id"], e)


def _straylock_resolved_orders() -> set[int]:
    """Order ids whose lock remainder was already resolved — one bulk
    read of the ``straylock:`` marks instead of a per-order probe (#3373)."""
    resolved: set[int] = set()
    for mark in monitor_marks_with_prefix("straylock:"):
        ref = mark.split(":", 1)[1]
        if ref.isdigit():
            resolved.add(int(ref))
    return resolved


async def _post_lock_resolved(cfg: ExchangeCfg, order_id: int) -> bool:
    """#5015 write-back: tell the exchange this order's lock is fully
    accounted for, so the retention purge may delete the row. Returns True
    only on a clean 200 — anything else (transient refusal, endpoint
    error) means the resolution was NOT recorded and the caller must not
    treat the order as written-back. The scan posts BEFORE writing its
    terminal straylock mark: a marked order is never rescanned, so a mark
    without the write-back would pin the order in the exchange forever."""
    try:
        status_code, _body = await _post_event(cfg, {"event": "order_lock_resolved", "order_id": order_id})
    # transport failure means the resolution was NOT recorded — caller must not treat it as written
    except Exception as e:  # noqa: BLE001
        logger.error("order_lock_resolved post failed for order %s: %s", order_id, e)
        return False
    if status_code != 200:
        logger.warning("order_lock_resolved for order %s refused with %s — retried next poll", order_id, status_code)
        return False
    return True


async def _mark_straylock(cfg: ExchangeCfg, order_id: int, outcome: str, already_written_back: bool) -> None:
    """Write the terminal straylock determination — but only once the
    resolution is recorded exchange-side (#5015). The write-back comes
    first: a marked order is never rescanned, so marking without the
    write-back would pin the order in the exchange retention forever.
    When the write-back fails transiently the order stays unmarked and
    the whole determination is retried next poll — idempotent because
    the refund-row insert dedupes on its UNIQUE(kind,ref_id) key."""
    if not already_written_back and not await _post_lock_resolved(cfg, order_id):
        return
    insert_monitor_mark(f"straylock:{order_id}", outcome=outcome)


def _lock_remainder_ait(cfg: ExchangeCfg, order_id: int, locked_ticks: int) -> Decimal | None:
    """The order's unspent lock remainder in AIT — locked minus the sum of
    every trade's amount+fee draw — or None while any trade is still live
    (a live settlement owes its draw, so no remainder is final yet)."""
    # Trade amounts are TEXT decimals — sum in Python for exactness.
    draws_rows = _ro_all(
        cfg,
        "SELECT amount, fee_ait FROM trades WHERE sell_order_id = ?",
        (order_id,),
    )
    draw_ait = Decimal(0)
    for d in draws_rows:
        draw_ait += Decimal(str(d["amount"])) + Decimal(str(d["fee_ait"] or "0"))
    live = _ro_one(
        cfg,
        "SELECT COUNT(*) FROM trades WHERE sell_order_id = ? AND "
        "settlement_state IS NOT NULL AND settlement_state NOT IN ('settled', 'refunded', 'failed')",
        (order_id,),
    )
    if live and int(live[0]):
        return None  # live settlements still owe their draw from the lock
    return Decimal(locked_ticks) / Decimal(_TICKS_PER_UNIT) - draw_ait


async def _refund_stranded_locks(cfg: ExchangeCfg, stats: dict[str, int]) -> None:
    """Funded SELL orders that closed without spending their whole lock. The
    remainder is locked_ait − Σ(trade draws); every trade consumes exactly
    its amount+fee from the lock regardless of outcome, so a live trade
    still owes its draw — refund only once none remain open.

    #3373: the remainder only ever shrinks (draws are immutable, the lock
    is fixed), so every terminal determination is marked ``straylock:<id>``
    and skipped — resolved orders stop paying the per-order exchange.db
    trade queries every poll. Orders with live trades stay unmarked: they
    must be re-checked until the last draw lands."""
    resolved = _straylock_resolved_orders()
    for row in _ro_all(
        cfg,
        "SELECT id, user_address, locked_ticks, backing_tx_hash, funded_state, status, lock_resolved_at FROM orders "
        "WHERE backing_tx_hash IS NOT NULL AND locked_ticks IS NOT NULL AND order_type = 'SELL' "
        "AND (status IN ('expired', 'cancelled', 'filled') OR funded_state = 'backing_expired')",
    ):
        order_id = int(row["id"])
        already_written_back = row["lock_resolved_at"] is not None
        if order_id in resolved:
            if not already_written_back:
                # #5015 migration: the mark predates the write-back — the
                # retention gate cannot see the resolution until it is
                # posted. Idempotent endpoint; once the exchange records it
                # the row shows lock_resolved_at and the re-posts stop.
                await _post_lock_resolved(cfg, order_id)
            continue
        if get_exchange_settlement("order_refund", order_id) is not None:
            await _mark_straylock(cfg, order_id, "already_refunded", already_written_back)
            continue
        remaining_ait = _lock_remainder_ait(cfg, order_id, int(row["locked_ticks"]))
        if remaining_ait is None:
            continue  # live settlements still owe their draw from the lock
        if remaining_ait <= 0:
            await _mark_straylock(cfg, order_id, "no_remainder", already_written_back)
            continue
        if remaining_ait <= _sweep_fee_ait():
            # Dust: cumulative-difference fees can leave a remainder that
            # costs more in sweep fee than it returns — leave it in escrow.
            await _mark_straylock(cfg, order_id, "dust", already_written_back)
            logger.info(
                "Order %s lock remainder %s AIT is at/below the %s AIT sweep fee — no order_refund",
                row["id"],
                remaining_ait,
                _sweep_fee_ait(),
            )
            continue
        sender = await _lock_sender(cfg, str(row["backing_tx_hash"]))
        outcome = await _ensure_order_refund(
            cfg, order_id, sender or str(row["user_address"]), remaining_ait, str(row["backing_tx_hash"]), remainder=True
        )
        if outcome in ("refunding", "no_sender", "duplicate"):
            # Every _ensure_order_refund outcome is terminal for this scan:
            # 'refunding' created the +order_id row; 'no_sender'/'duplicate'
            # left an operator-parked or already-held row — and the parked
            # row keys on a lock-derived ref_id the order_refund probe
            # above cannot see, so without the mark these orders rescan
            # (and re-park-dedupe) forever.
            await _mark_straylock(cfg, order_id, outcome, already_written_back)
        if outcome == "refunding":
            stats["refunds"] += 1


async def _scan_backing(cfg: ExchangeCfg, head: int | None) -> dict[str, int]:
    """Expire order backing whose window lapsed, reconcile stranded BUY
    debits, and create order_refund rows for expired/cancelled funded SELL
    orders whose lock remainder is stranded once all their trades resolve."""
    stats = {"expired": 0, "debits": 0, "refunds": 0}
    await _expire_order_backings(cfg, head, stats)
    await _refund_stranded_debits(cfg, stats)
    await _refund_stranded_locks(cfg, stats)
    return stats


async def _lock_sender(cfg: ExchangeCfg, backing_tx_hash: str) -> str | None:
    """The recorded lock's sender — the refund goes to whoever sent it, not
    blindly to the order owner (same stranger-lock rule as the sell lane).

    #3349: cursor-bounded scan window first, then a bounded deep
    # continuation below its floor — a lock older than the window still
    # resolves instead of silently refunding the order owner."""
    want = _norm_tx_hash(backing_tx_hash)
    try:
        txs = await sellmon._fetch_transfers_scan(cfg.escrow.escrow_address)
    # probe containment — unreadable means unproven
    except Exception:  # noqa: BLE001
        return None
    for tx in txs:
        if _norm_tx_hash(tx.get("tx_hash") or tx.get("hash")) == want:
            return tx.get("sender") or tx.get("from")
    floor = sellmon._escrow_window_floor(txs)
    if floor is None:
        return None
    try:
        deep = await sellmon._fetch_escrow_below(cfg.escrow.escrow_address, floor)
    # probe containment — unreadable means unproven
    except Exception:  # noqa: BLE001
        return None
    for tx in deep:
        if _norm_tx_hash(tx.get("tx_hash") or tx.get("hash")) == want:
            return tx.get("sender") or tx.get("from")
    return None


# ---------------------------------------------------------------------------
# Lane 4 — trade settlement driver
# ---------------------------------------------------------------------------


def _settlement_preflight() -> tuple[ExchangeCfg | None, str | None]:
    """The env/key gate every poll passes: returns (cfg, None) when the lane
    may run, else (None, the skip reason the summary reports verbatim)."""
    enabled, reason = exchange_config_status()
    if not enabled:
        return None, reason
    try:
        cfg = _exchange_config()
    except ValueError as e:
        return None, str(e)
    # Cheap per-poll gate: stat-only slot hygiene, no decrypt — full key
    # validation runs once at loop startup and inside every signing call
    # (#3358).
    try:
        sellmon._check_key_slot_file(cfg.escrow.escrow_wallet_path, "escrow wallet")
    except sellmon._CredentialMissing as e:
        return None, f"escrow key slot unusable: {e}"
    # #3328: the ETH release key is preflighted too — a bad/missing key
    # must park the whole lane, not fail row-by-row into the refund path.
    release_key, release_key_error = wdm._validate_release_key()
    if not release_key:
        return None, release_key_error
    if not wdm.ETH_WALLET_ADDRESS:
        return None, "ETH_WALLET_ADDRESS not set"
    return cfg, None


async def _run_lane(
    summary: dict[str, Any], key: str, label: str, awaitable: Any, dedup: wdm.PollLogDedup | None = None
) -> None:
    """One poll lane: a failure lands in the summary as 'failed: …' and is
    logged — the other lanes still run."""
    dedup = wdm.PollLogDedup.ensure(dedup, logger)
    try:
        summary[key] = await awaitable
    # lane containment — other lanes still run
    except Exception as e:  # noqa: BLE001
        poll_log = dedup.warning if wdm.is_transient_rpc_error(e) else dedup.error
        poll_log("%s failed this poll: %s", label, e)
        summary[key] = f"failed: {e}"


async def _drain_open_settlements(cfg: ExchangeCfg, summary: dict[str, Any]) -> None:
    # In-flight sweeps resolve first — a sealed outflow frees the
    # serialized escrow slot before any new sweep initiation runs.
    open_rows = get_open_exchange_settlements()
    worklist = [r for r in open_rows if r["status"] in ("settling", "refunding")]
    worklist += [r for r in open_rows if r["status"] not in ("settling", "refunding")]
    processed = 0
    for row in worklist:
        try:
            await _process_settlement(cfg, row)
            processed += 1
        # row containment — one bad settlement must not kill the drain
        except Exception as e:  # noqa: BLE001
            logger.error("Error processing settlement %s: %s", row.get("id"), e)
    summary["processed"] = processed


async def poll_exchange_settlements_once(dedup: wdm.PollLogDedup | None = None) -> dict[str, Any]:
    """Run a single settlement poll cycle."""
    dedup = wdm.PollLogDedup.ensure(dedup, logger)
    cfg, skip_reason = _settlement_preflight()
    if cfg is None:
        return {"skipped": True, "reason": skip_reason}

    _ensure_db()
    summary: dict[str, Any] = {"skipped": False}

    try:
        head: int | None = await sellmon._chain_height()
    # height probe containment — lane skipped this poll
    except Exception as e:  # noqa: BLE001
        poll_log = dedup.warning if wdm.is_transient_rpc_error(e) else dedup.error
        poll_log("Chain height unavailable — expiry lane skipped this poll: %s", e)
        head = None

    await _run_lane(summary, "locks", "Escrow lock scan", _scan_order_locks(cfg, head), dedup)
    await _run_lane(summary, "credits", "Prepay scan", _scan_prepay_credits(cfg, head), dedup)
    await _run_lane(summary, "backing", "Backing scan", _scan_backing(cfg, head), dedup)

    try:
        new_rows = _ensure_trade_rows(cfg)
        summary["new_rows"] = {"created": new_rows["created"]}
        summary["no_payout_skipped"] = new_rows["no_payout_skipped"]
    # lane containment
    except Exception as e:  # noqa: BLE001
        logger.error("Trade-row ensure failed this poll: %s", e)
        summary["new_rows"] = f"failed: {e}"

    await _drain_open_settlements(cfg, summary)
    await _run_lane(summary, "mirrored", "Mirror pass", _mirror_pass(cfg), dedup)
    return summary


async def exchange_settlement_loop() -> None:
    """Main loop for the exchange settlement monitor."""
    enabled, reason = exchange_config_status()
    if not enabled:
        logger.info("Exchange settlement monitor disabled: %s", reason)
        return
    try:
        cfg = _exchange_config()
    except ValueError as e:
        logger.error("Exchange settlement monitor refused to start: %s", e)
        return
    key_error = sellmon._validate_escrow_key(cfg.escrow)
    if key_error:
        logger.error("Exchange settlement monitor disabled: %s", key_error)
        return
    _ensure_db()
    logger.info(
        "Starting exchange settlement monitor (escrow %s, endpoint %s)",
        cfg.escrow.escrow_address,
        cfg.exchange_url,
    )
    logger.info("Exchange settlement poll interval: %ss", cfg.poll_interval)
    skip_warner = wdm.PollSkipWarner(logger)
    dedup = wdm.PollLogDedup(logger)
    while True:
        if not _exchange_polling_enabled:
            logger.info("Exchange settlement auto-poll disabled, sleeping")
            await asyncio.sleep(1)
            continue
        try:
            summary = await poll_exchange_settlements_once(dedup)
            skip_warner.note(summary, "Exchange settlement monitor")
            if not summary.get("skipped"):
                # INFO on settlements processed, rows created, or a
                # new_rows failure string; DEBUG on routine empty polls.
                new_rows = summary.get("new_rows")
                did_work = (
                    summary.get("processed", 0) > 0
                    or (isinstance(new_rows, dict) and new_rows.get("created", 0) > 0)
                    or isinstance(new_rows, str)
                )
                log = logger.info if did_work else logger.debug
                log("Exchange settlement poll completed: %s", summary)
        # poll containment — a failed pass must not end the monitor loop
        except Exception as e:  # noqa: BLE001
            logger.error("Error in exchange settlement loop: %s", e)
        for _ in range(cfg.poll_interval):
            if not _exchange_polling_enabled:
                break  # type: ignore[unreachable]
            await asyncio.sleep(1)


def start_exchange_settlement_monitoring() -> asyncio.Task[None] | None:
    """Start the exchange settlement monitor as an asyncio task — one
    disabled log line and None when unconfigured. Never falls back to
    another key."""
    enabled, reason = exchange_config_status()
    if not enabled:
        logger.info("Exchange settlement monitor disabled: %s", reason)
        return None
    try:
        _exchange_config()
    except ValueError as e:
        logger.error("Exchange settlement monitor refused to start: %s", e)
        return None
    try:
        return create_task_with_logging(exchange_settlement_loop(), name="exchange_settlement_monitor")
    except RuntimeError:
        # #3380: no fallback thread — the lane's module asyncio locks
        # (AIT_ESCROW_SWEEP_LOCK et al.) are loop-bound, so a second loop
        # in a spawned thread would split their exclusion. The only caller
        # is the app lifespan, which always has a running loop; anything
        # else is a wiring bug and must be loud, not silently degraded.
        logger.error("No running event loop — exchange settlement monitor not started")
        return None


def is_exchange_polling_enabled() -> bool:
    """Return whether the exchange settlement auto-poll loop is enabled."""
    return _exchange_polling_enabled


def set_exchange_polling_enabled(enabled: bool) -> None:
    global _exchange_polling_enabled
    _exchange_polling_enabled = enabled
