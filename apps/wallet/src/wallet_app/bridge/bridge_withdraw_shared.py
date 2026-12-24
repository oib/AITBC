"""Shared helpers for the bridge withdrawal monitor (#3803 split).

Leaf utilities extracted from ``bridge_withdraw_monitor`` under the
module-size ratchet: pure predicates, chain-RPC read helpers, the
skip-warning rate limiter, and small config constants. Everything here is
self-contained — no imports back into the monitor — and the monitor
re-exports every name so ``wdm.X`` callers and monkeypatch sites resolve
exactly as before.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from decimal import InvalidOperation
from typing import Any, cast

import httpx

from aitbc.crypto.signature_recovery import canonical_address
from aitbc_errors import AITBCError
from wallet_app.utc_time import parse_stored, utc_now

from .bridge_restore_window import service_start_ts

from .bridge_db import get_withdrawal_by_ait_tx_hash
from .bridge_withdraw_config import NETWORK_CHAIN_IDS, chain_id_for_network

# Expected failure surface: ETH/EVM RPC HTTP I/O (httpx), lazy eth_*
# imports (ImportError), key/address decode (ValueError/TypeError),
# sqlite bridge-store errors, Decimal/JSON decode, and data-shape errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    sqlite3.Error,
    AITBCError,
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus the eth_keys/eth_utils signature-failure types.

    Resolved lazily inside the except expression (#3884): a real
    ``BadSignature``/``ValidationError`` can only be raised by a call that
    already imported the eth stack, so this keeps eth_keys/eth_utils/eth_hash
    out of the module's import graph. Import failure degrades to the base
    tuple, matching an environment without the optional eth deps installed.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from eth_keys.exceptions import BadSignature
            from eth_utils.exceptions import ValidationError as EthValidationError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (BadSignature, EthValidationError)
    return _ops_error_types_cache


ETH_NETWORK = os.getenv("ETH_NETWORK", "sepolia")
BLOCKCHAIN_RPC_URL = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
# F3: page size for the BRIDGE_WITHDRAW scan and a per-poll page cap — a
# backlog deeper than the cap drains over subsequent polls because every
# fetched row is ledgered before the next page is fetched.
_WITHDRAW_PAGE_SIZE = 50
_MAX_PAGES_PER_POLL = 20

# Kept as the historical private re-export name; the authoritative map and
# strict resolver live in bridge_withdraw_config (#3339).
_NETWORK_CHAIN_IDS = NETWORK_CHAIN_IDS


def _eth_chain_id() -> int:
    """Return the configured chain id; unknown networks refuse to sign (#3339)."""
    return chain_id_for_network(ETH_NETWORK)


def _is_valid_eth_address(address: str) -> bool:
    """Return True if ``address`` is a canonical 42-character 0x address."""
    try:
        normalized = canonical_address(address)
    except _ops_error_types():
        return False
    return normalized.startswith("0x") and len(normalized) == 42


def is_transient_rpc_error(exc: BaseException) -> bool:
    """True for httpx transport-level failures against the chain RPC.

    Connect/timeout/pool/protocol errors mean the request never got a
    response — the expected shape of a co-located ``aitbc-blockchain-rpc``
    restart during a deploy, or a dropped connection. They self-heal on the
    next poll and are warning-class (#2753: a routine restart produced four
    ERROR lines in one cycle and tripped AITBCJournalErrors). A real RPC
    outage still surfaces through the rpc unit's own alerting.
    """
    return isinstance(exc, httpx.TransportError)


class PollSkipWarner:
    """Rate-limits 'poll skipped' warnings for the bridge monitor loops.

    A skipped poll used to be invisible: the summary only reaches the loop's
    DEBUG path, so a dead key slot or config drift stalled the settlement and
    refund lanes for ~2 days with zero log lines (#2354 — the 19→21 Nov
    ait-sell-escrow outage). The first skip warns immediately; while skips
    persist it re-warns every ``interval_seconds`` with the consecutive count.
    """

    def __init__(self, log: Any, *, interval_seconds: float = 900.0) -> None:
        self._log = log
        self._interval = interval_seconds
        self._last_warn = 0.0
        self.streak = 0

    def note(self, summary: dict[str, Any], label: str) -> None:
        """Record one poll summary; warn on the skip transition and periodically."""
        if not summary.get("skipped"):
            self.streak = 0
            return
        self.streak += 1
        now = time.monotonic()
        if now - self._last_warn < self._interval:
            return
        self._last_warn = now
        self._log.warning(
            "%s poll skipped (%d consecutive): %s",
            label,
            self.streak,
            summary.get("reason", "unknown"),
        )


class PollLogDedup:
    """Rate-limits repeated identical per-poll failure logs (#4498).

    A monitor that fails the same way every cycle otherwise logs the
    identical line hundreds of times in a row — zero incremental
    information per line, full journald IO cost each time, and genuinely
    new warnings buried between the repeats. Keyed on the message template:
    the first occurrence emits immediately, repeats are suppressed for
    ``interval_seconds`` and then re-emitted with the suppressed count.
    A different template is a different key — new information never waits.

    Drop-in for the ``poll_log = logger.warning if transient else
    logger.error`` chooser shape: the monitor loop owns one instance and
    passes it down the poll cycle; direct one-shot invocations (tests,
    admin commands) get a fresh instance and behave exactly as before.
    """

    def __init__(self, log: Any, *, interval_seconds: float = 900.0) -> None:
        self._log = log
        self._interval = interval_seconds
        self._state: dict[tuple[str, str], tuple[float, int]] = {}

    @classmethod
    def ensure(cls, dedup: PollLogDedup | None, log: Any) -> PollLogDedup:
        """Return the given instance or a fresh one — keeps the fallback
        branch out of the poll functions (c901 ratchet)."""
        return dedup if dedup is not None else cls(log)

    def warning(self, msg: str, *args: Any) -> None:
        self._emit("warning", msg, args)

    def error(self, msg: str, *args: Any) -> None:
        self._emit("error", msg, args)

    # State is keyed on rendered messages, so a chatty-but-volatile failure
    # stream would grow the dict without bound — cap it. Entries older than
    # the window only carry their suppressed count; evicting them loses at
    # most that annotation, never an emission.
    _STATE_CAP = 512

    def _emit(self, level: str, msg: str, args: tuple[Any, ...]) -> None:
        now = time.monotonic()
        # Render exactly like logging does — the rendered text is the identity
        # of the failure. Unformattable messages emit without dedup rather
        # than risk being lost.
        try:
            rendered = msg % args if args else msg
        except Exception:  # noqa: BLE001
            getattr(self._log, level)(msg, *args)
            return
        key = (level, rendered)
        if len(self._state) >= self._STATE_CAP:
            self._state = {k: v for k, v in self._state.items() if now - v[0] < self._interval}
            if len(self._state) >= self._STATE_CAP:
                # A volatile stream fills the cap inside one window — evict the
                # oldest quarter. Loss is bounded to suppressed-count annotations.
                ordered = sorted(self._state.items(), key=lambda kv: kv[1][0])
                self._state = dict(ordered[len(ordered) // 4 :])
        last, suppressed = self._state.get(key, (0.0, 0))
        if last and now - last < self._interval:
            self._state[key] = (last, suppressed + 1)
            return
        self._state[key] = (now, 0)
        suffix = f" (+{suppressed} identical repeats suppressed)" if suppressed else ""
        getattr(self._log, level)(msg + suffix, *args)


def tx_sealed_confirmed(tx: dict[str, Any]) -> bool:
    """#1916: sealed-for-money-movement means ``status == 'confirmed'`` AND a
    ``block_height``. ``sync_block_import`` stores apply-failed txs as
    ``status='failed'`` WITH a block_height — height alone is not proof the
    AIT leg applied, and a failed leg must never release real value."""
    return tx.get("block_height") is not None and (tx.get("status") or "") == "confirmed"


async def ref_carrier_provably_dead(tx: dict[str, Any], account_nonce: int | None) -> bool:
    """#5199: True when an unsealed reference-carrying transfer can never
    seal — its nonce slot is consumed, i.e. the sender account's nonce has
    moved past the transfer's own nonce. This is the same dead proof the
    redrive command applies to recorded intents (#3365), generalised to
    scan rows: 'rejected' is a documented NON-terminal listing (the
    identical tx can still seal while its slot is free, #2745/#3326), so
    only the nonce comparison decides.

    #5217: the account nonce is the caller's — read ONCE before the first
    transfer-list page. The node writes the counter and the confirmed
    status in one commit, so a carrier that consumed its own nonce before
    that read also shows confirmed in the subsequently read list; a
    refused-looking row compared against the early counter is dead only
    because some OTHER transfer took the slot. Comparing against a nonce
    read AFTER the list is the auditor's race: the carrier itself can
    seal between the two reads, move the counter past its own slot, and
    look dead in the instant it lands — the scan then proves a false
    absence and the lane signs the duplicate.

    Every unproven input reads False — a missing/unparseable nonce on the
    row, or a caller that could not read the counter (None) — because dead
    is never guessed: the scans fail closed on inconclusive exactly as
    before."""
    if account_nonce is None:
        return False
    try:
        nonce = int(tx.get("nonce"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return account_nonce > nonce


async def scan_counter_snapshot(sender: str) -> int | None:
    """#5217: the one account-counter read a scan compares every dead
    verdict against — taken before the first transfer-list page so the
    ordering above holds. None when the account view is unreadable: the
    scan may still complete when no inconclusive carrier appears, and any
    dead verdict it does need fails closed exactly as before."""
    try:
        from .sell_escrow_monitor import _account_view  # deferred — circular with the monitor lane

        account_nonce, _balance = await _account_view(sender)
        return int(account_nonce)
    # any account-view failure is unproven — broad catch deliberate
    except Exception:  # noqa: BLE001
        return None


def canonical_recheck_verdict(canonical: dict[str, Any] | None) -> tuple[str, str | None]:
    """#2920: classify the canonical re-check view before release.

    Returns ``("orphaned", reason)`` when the tx provably left the chain or
    its AIT leg failed, ``("pending", None)`` for the unsealed views —
    ``state == 'pending'`` (pooled but unsealed, a reorged-out withdraw
    awaiting re-seal) and ``status == 'rejected'`` (apply-rejected, a
    documented NON-terminal listing: the identical tx can still seal,
    #2745/#3326) — and ``("confirmed", None)`` when the sealed canonical
    row may proceed to the depth check."""
    if canonical is None:
        return "orphaned", "withdraw tx no longer sealed in the canonical chain — the reorg un-burned the AIT"
    if canonical.get("state") == "pending" or (canonical.get("status") or "") in ("pending", "rejected"):
        return "pending", None
    if (canonical.get("status") or "") != "confirmed":
        return "orphaned", f"canonical AIT leg status {canonical.get('status')!r} — the burn never applied"
    return "confirmed", None


async def pending_mempool_txs(
    get: Any,
    *,
    base_url: str,
    chain_id: str | None,
    limit: int,
    timeout: float | None = 10.0,
    sender: str | None = None,
) -> tuple[list[Any] | None, BaseException | None]:
    """Pending mempool transactions via ``GET {base_url}/rpc/mempool``.

    The single probe shared by the mint nonce floor, the refund nonce
    floor, and the refund-retry existence scan (#4229/#4230). Returns
    ``(transactions, None)`` on success — ``[]`` is a proven-empty pool —
    or ``(None, error)`` on any probe miss: transport error, non-2xx, a
    malformed body, or the node's explicit ``nonce_view_complete: false``
    "cannot classify" answer. Callers own the degrade contract: nonce
    floors fall back to the sealed nonce, the refund-retry scan must
    refuse rather than prove absence on a miss.

    ``nonce_view=true`` is always requested (#2745): entries whose exact
    hash the chain already rejected stop occupying their nonce slot, and
    dead envelopes stop matching the refund-existence scan. Nodes
    predating the parameter ignore it and answer the ordinary unmarked
    listing, which still counts every occupant — conservative.

    ``get`` is any ``async get(url, **kwargs) -> Response`` —
    ``SharedHttpClient.get`` or a bound ``httpx.AsyncClient.get``.

    ``sender`` scopes the listing to one sender's pending entries
    (#4462): with ``nonce_view`` the node judges completeness over that
    sender's set (#4446), so a chain-wide backlog above ``limit`` cannot
    turn every probe into "cannot classify". Every current caller signs
    as one known account, so all pass it; ``None`` keeps the global view.
    Nodes predating the parameter ignore it.
    """
    params: dict[str, Any] = {"chain_id": chain_id, "limit": limit, "nonce_view": "true"}
    if sender:
        params["sender"] = sender
    kwargs: dict[str, Any] = {"params": params}
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        resp = await get(f"{base_url}/rpc/mempool", **kwargs)
        resp.raise_for_status()
        data = resp.json()
    except _ops_error_types() as e:
        return None, e
    if not isinstance(data, dict):
        return None, ValueError("mempool probe returned a non-object body")
    if data.get("nonce_view_complete") is False:
        return None, ValueError("mempool nonce view incomplete")
    txs = data.get("transactions")
    return (txs if isinstance(txs, list) else []), None


async def _fetch_withdraw_tx(ait_tx_hash: str) -> dict[str, Any] | None:
    """Canonical view of a BRIDGE_WITHDRAW tx, or None if the chain no longer seals it."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f"{BLOCKCHAIN_RPC_URL}/rpc/transaction/{ait_tx_hash}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = response.json()
        return cast(dict[str, Any], data) if isinstance(data, dict) else None


def _withdrawal_release_intent_recorded(ait_tx_hash: str) -> bool:
    """#3327/#3328: True when the row carries a persisted release intent.

    The intent write (``eth_tx_hash`` + ``release_nonce``) lands before
    broadcast; only a failure AFTER it may reach the not-sent resolver.
    A pre-intent failure — gas/estimate RPC, balance read, low float,
    release-key or flock fault — left nothing on chain, so the row must
    stay open for retry, never be refunded as 'not_sent'. An unreadable
    row answers False: leaving it is always the safe side.
    """
    try:
        row = get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    # unreadable row: do not resolve blind
    except Exception:  # noqa: BLE001
        return False
    if not row:
        return False
    return bool(row.get("eth_tx_hash") or row.get("release_nonce") is not None)


def _receipt_status(receipt: dict[str, Any]) -> int:
    """Normalize an eth_getTransactionReceipt status (hex string or int) to int."""
    status = receipt.get("status")
    return int(status, 16) if isinstance(status, str) else int(status or 0)


def _release_intent_age_seconds(row: dict[str, Any]) -> float:
    """Seconds since the release intent was persisted for this row.

    ``released_at`` is stamped only by the releasing-family status writes
    (#2922) — for an in-flight row it is the moment the
    'releasing'/'releasing_retry' intent (nonce + deterministic hash)
    was written, i.e. the broadcast time; bookkeeping writes no longer
    refresh it (#3342). A missing or unparseable value means infinitely
    old — no grace — so crash-recovery rows keep their previous resolution.
    """
    raw = row.get("released_at")
    if not raw:
        return float("inf")
    try:
        return (utc_now() - parse_stored(raw)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


async def get_bridge_withdraw_transactions(before_id: int | None = None) -> list[dict[str, Any]]:
    """Fetch a page of BRIDGE_WITHDRAW transactions, newest first.

    ``before_id`` pages backwards: pass the lowest ``transaction_id`` seen
    so far to fetch the next-older page (F3 — a burst larger than the page
    size must not strand rows beyond the first 50).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        url = f"{BLOCKCHAIN_RPC_URL}/rpc/transactions"
        params: dict[str, str | int] = {
            "transaction_type": "BRIDGE_WITHDRAW",
            "limit": _WITHDRAW_PAGE_SIZE,
        }
        if before_id is not None:
            params["before_id"] = before_id
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            return cast(list[dict[str, Any]], data.get("transactions", []))
        if isinstance(data, list):
            return cast(list[dict[str, Any]], data)
        return []


async def _fetch_chain_head_height() -> int | None:
    """Current chain head height, or None when the RPC cannot say."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f"{BLOCKCHAIN_RPC_URL}/rpc/height")
        response.raise_for_status()
        height = response.json().get("height")
        return int(height) if height is not None else None


# ---------------------------------------------------------------------------
# #5092: first-release chain-evidence scan (restore double-pay gate)
# ---------------------------------------------------------------------------

# How far back the first-release scan may walk before it must admit it
# cannot reach the row's time horizon. Rows whose horizon sits deeper are
# exactly the ancient-restore population — operator review is the right
# posture for them, so the cap verdict is hold-shaped, never a guess.
_FIRST_RELEASE_SCAN_MAX_BLOCKS = int(os.getenv("BRIDGE_FIRST_RELEASE_SCAN_MAX_BLOCKS", "5000"))
# #5202: one failed call must not throw the whole scan away — each block /
# receipt fetch is retried a bounded number of times before the scan
# concedes inconclusive. The backoff stays small: the scan already runs
# inside the poll loop, and a flaky endpoint must not stall the lane
# either. Tests zero the backoff.
_SCAN_RPC_ATTEMPTS = int(os.getenv("BRIDGE_SCAN_RPC_ATTEMPTS", "3"))
_SCAN_RPC_BACKOFF = float(os.getenv("BRIDGE_SCAN_RPC_BACKOFF", "0.2"))
# #5202: the era skip compares a chain-consensus seal stamp against the
# host-clock service start — the margin is the cross-clock skew allowance.
# Deliberately small: sales sealed within the margin after startup still
# scan, which costs a shallow walk at worst.
_ERA_SKIP_MARGIN_SECS = float(os.getenv("BRIDGE_SCAN_ERA_SKIP_MARGIN", "120"))


async def _scan_rpc_call(rpc_call: Any, method: str, params: list[Any]) -> Any:
    """One rpc call with the scan's bounded retry — #5202. Any failure is
    retried up to ``_SCAN_RPC_ATTEMPTS`` total tries; the last failure
    raises, so the scan's own inconclusive mapping is unchanged for a
    genuinely dead endpoint."""
    # read through the module namespace at call time — import-time constants
    # make the knobs untestable; harnesses monkeypatch the attributes.
    attempts = max(1, int(globals()["_SCAN_RPC_ATTEMPTS"]))
    backoff = float(globals()["_SCAN_RPC_BACKOFF"])
    for attempt in range(attempts):
        try:
            return await rpc_call(method, params)
        # any RPC failure is retryable — broad catch deliberate; the scan
        # itself decides inconclusive when the budget runs out
        except Exception:  # noqa: BLE001
            if attempt + 1 >= attempts:
                raise
            if backoff > 0:
                await asyncio.sleep(backoff)
    # unreachable: attempts is at least 1, so the loop only exits through
    # a return or the final re-raise
    raise RuntimeError("scan rpc retry loop exited without a verdict")


def _scan_tx_matches_payment(
    tx: dict[str, Any], *, wallet: str, dest: str, want_value: int | None, exclude: frozenset[str]
) -> bool:
    """One scanned tx's payment verdict for the first-release gate —
    sender + recipient + exact value, never a hash the ledger already
    attributes to another row (#5022 exclusion discipline). ``want_value``
    of None matches ANY value (#5200): the withdrawal lane re-prices at
    release time, so the original payment's amount is whatever the price
    was then — an unexplained payment to the same recipient is hold
    evidence at any amount."""
    if str(tx.get("from") or "").lower() != wallet:
        return False
    if str(tx.get("to") or "").lower() != dest:
        return False
    if want_value is not None:
        try:
            if int(tx.get("value") or "0x0", 16) != want_value:
                return False
        except (TypeError, ValueError):
            return False
    return str(tx.get("hash") or "").lower() not in exclude


async def _block_payment_verdict(
    rpc_call: Any,
    block: dict[str, Any],
    wallet_l: str,
    dest_l: str,
    amount_wei: int | None,
    exclude: frozenset[str],
    num: int,
) -> tuple[str | None, dict[str, Any]]:
    """One block's payment-scan verdict for the first-release gate —
    (None, {}) when nothing proven, ('match'|'inconclusive', detail)
    otherwise. A reverted or failed match moves no value and is skipped.
    """
    for tx in block.get("transactions") or []:
        if not isinstance(tx, dict):
            continue
        if not _scan_tx_matches_payment(tx, wallet=wallet_l, dest=dest_l, want_value=amount_wei, exclude=exclude):
            continue
        tx_hash = str(tx.get("hash") or "")
        try:
            receipt = await _scan_rpc_call(rpc_call, "eth_getTransactionReceipt", [tx_hash])
        # any RPC failure is inconclusive — broad catch deliberate
        except Exception as e:  # noqa: BLE001
            return "inconclusive", {"detail": f"receipt fetch failed: {e}"}
        status = str((receipt or {}).get("status") or "")
        if receipt is not None and status in ("0x1", "1", "0x01"):
            try:
                found_value: int | None = int(tx.get("value") or "0x0", 16)
            except (TypeError, ValueError):
                found_value = None
            mismatch = (
                f"; its amount {found_value} wei differs from the row's {amount_wei} wei"
                if amount_wei is not None and found_value is not None and found_value != amount_wei
                else ""
            )
            return "match", {
                "tx_hash": tx_hash,
                "detail": f"sealed payment in block {num}{mismatch}",
                "value_wei": found_value,
            }
    return None, {}


def refund_scan_operator_clearance(
    row: dict[str, Any], *, payment_may_have_arrived: bool, refund_intent_live: bool
) -> str | None:
    """#5228: the operator's stored scan-evidence approval, both refund lanes.

    Verdicts:
    - ``"approved"`` — the row carries operator clearance and no contradicting
      chain evidence: the approval replaces the scan verdict, the scan does
      not run.
    - ``"contradiction"`` — the row carries clearance AND its own chain
      evidence: the approval covers the scan's uncertainty only, never
      recorded chain truth — the refund must hold for deliberate
      reconciliation.
    - ``None`` — no clearance stored; the scan decides.

    #5242: the evidence inputs are resolved by the caller, because presence
    is not truth. A recorded ETH payment hash is written before the send —
    only a payment that may have arrived contradicts (outcome ``sent`` or
    ``unknown``; a proven ``not_sent`` moved no value and is no evidence).
    A persisted refund envelope contradicts only while it may still seal —
    one whose nonce a foreign transaction consumed is dead paper, and the
    approved refund must sign fresh rather than hold forever.
    """
    if str(row.get("first_release_scan") or "") != "operator_cleared":
        return None
    if payment_may_have_arrived or refund_intent_live:
        return "contradiction"
    return "approved"


async def resolve_refund_clearance_evidence(
    row: dict[str, Any],
    *,
    outcome_probe: Any,
    find_outflow: Any,
    account_nonce_view: Any,
) -> tuple[bool, bool]:
    """#5242: (payment_may_have_arrived, refund_intent_live) for the
    operator-clearance verdict — both lanes share the resolution exactly.

    ``outcome_probe`` is the lane's release-outcome verifier; it runs only
    when a payment attempt is recorded. The envelope probe runs only when
    one is persisted. Absent evidence inputs cost nothing."""
    payment_outcome = None
    if row.get("eth_tx_hash") or row.get("release_nonce") is not None:
        payment_outcome, _reason = await outcome_probe(row)
    payment_may_have_arrived = payment_outcome is not None and payment_outcome != "not_sent"
    intent_live = False
    if row.get("escrow_out_tx"):
        if find_outflow is None:
            intent_live = True  # no probe possible — fail closed
        else:
            intent_live = await refund_intent_still_live(row, find_outflow=find_outflow, account_nonce_view=account_nonce_view)
    return payment_may_have_arrived, intent_live


async def refund_intent_still_live(
    row: dict[str, Any],
    *,
    find_outflow: Any,
    account_nonce_view: Any,
) -> bool:
    """#5242: whether the row's persisted sweep intent is live chain evidence.

    True when the signed blob may still seal (its nonce unconsumed) or the
    AIT already left (a sealed outflow matches the blob's own nonce,
    recipient, amount and reference). False only on positive death — the
    exact adjudication the in-flight resolver owns: the escrow account
    nonce moved past the blob's nonce with no matching seal, so the
    envelope can never land. Every unreadable input fails closed True —
    live is never guessed, and a contradiction on unverifiable evidence is
    the safe hold."""
    raw = row.get("escrow_out_tx")
    if not raw:
        return False
    try:
        blob = json.loads(str(raw))
        if not isinstance(blob, dict):
            return True
        nonce_raw = row.get("escrow_out_nonce")
        if nonce_raw is None:
            nonce_raw = blob.get("nonce")
        if nonce_raw is None:
            return True  # no nonce anywhere — undecidable, fail closed
        nonce = int(nonce_raw)
        to_address = str(blob.get("to") or "")
        amount_units = int(blob.get("amount"))  # type: ignore[arg-type]
        payload = blob.get("payload") or {}
        ref = str(payload.get("sell_ref") or payload.get("exs_ref") or "")
    except (TypeError, ValueError, AttributeError):
        return True  # unreadable intent — undecidable, fail closed
    try:
        outflow = await find_outflow(nonce, to_address, amount_units, ref)
    # any scan failure is unproven — broad catch deliberate
    except Exception:  # noqa: BLE001
        return True
    if outflow is not None:
        return True  # the AIT left — real evidence, the contradiction's core case
    try:
        account_nonce = await account_nonce_view()
    # any account-view failure is unproven — broad catch deliberate
    except Exception:  # noqa: BLE001
        return True
    if account_nonce is None:
        return True
    # nonce still free -> the signed blob may seal at any time -> live.
    # consumed with no matching seal -> a foreign tx took the slot -> dead.
    return int(account_nonce) <= nonce


def refund_scan_hold_detail(scan: dict[str, Any], eth_amount_raw: Any, dest: str) -> str | None:
    """#5228: the refund-scan verdict mapped to a hold reason, shared by both
    lanes — None when the scan is clean (the refund may proceed), otherwise
    the hold-ready detail text. match and every unprovable shape hold."""
    verdict = scan.get("verdict")
    if verdict == "clean":
        return None
    if verdict == "match":
        return (
            f"refund-time ETH payment scan found a sealed payment {scan.get('tx_hash')} "
            f"of exactly {eth_amount_raw} ETH to {dest} — refunding would double-compensate"
        )
    return f"refund-time ETH payment scan verdict {verdict} — absence unprovable ({scan.get('detail')})"


def approval_coverage_ts(row: dict[str, Any]) -> float | None:
    """#5243: the operator attestation's epoch time — the boundary of what
    the approval covers. None when the row carries no usable approval: no
    clearance, or no readable stamp. A timestamp-less approval is the
    legacy/restored shape and covers no concrete evidence — the operator
    re-approves deliberately, which stamps the time."""
    if str(row.get("first_release_scan") or "") != "operator_cleared":
        return None
    raw = row.get("first_release_scan_at")
    if not raw:
        return None
    try:
        return parse_stored(str(raw)).timestamp()
    except (TypeError, ValueError):
        return None


def scan_evidence_covered_by_approval(row: dict[str, Any], scan: dict[str, Any]) -> bool:
    """#5243: whether the scan's concrete match evidence is covered by the
    row's operator approval — true only when the evidence sealed strictly
    before the attestation, i.e. it is what the operator looked at.
    Evidence sealed at or after the attestation cannot have been seen:
    the restored-backup shape is exactly a payment sealed after the
    approval the backup carries, and it must hold. Unreadable inputs are
    never covered — concrete evidence defaults to holding."""
    if scan.get("verdict") != "match":
        return False
    coverage = approval_coverage_ts(row)
    evidence_ts = scan.get("evidence_ts")
    if coverage is None or evidence_ts is None:
        return False
    try:
        return float(evidence_ts) < coverage
    except (TypeError, ValueError):
        return False


def refund_scan_structural_gate(row: dict[str, Any], *, approved: bool) -> tuple[str, str | None]:
    """#5243: the structural no-scan decision for the refund-time scan.
    A row the scan can never evaluate — no priced amount (the original
    payment is unmatchable by construction), no usable created_at horizon —
    has no scan-based protection either way: evidence can never be
    produced, the temporal binding is moot, and the operator's attestation
    is the designed exit exactly as #5228 pinned it (without coverage the
    row would be permanently unrefundable). Returns (action, detail):
    ``("proceed", None)`` — covered structural shape, no scan possible;
    ``("hold", detail)`` — structural uncertainty, unapproved;
    ``("scan", None)`` — the scan may run."""
    eth_amount_raw = row.get("eth_amount")
    if eth_amount_raw in (None, "", "0"):
        if approved:
            return ("proceed", None)
        return (
            "hold",
            "refund-time ETH payment scan cannot run — the row carries no priced amount "
            "(post-restore the original timeline may have priced and paid after the backup); "
            "the deadline alone is not proof that nothing was paid",
        )
    try:
        parse_stored(str(row.get("created_at") or ""))
    except (TypeError, ValueError):
        if approved:
            return ("proceed", None)
        return ("hold", "refund-time ETH payment scan has no usable created_at horizon")
    return ("scan", None)


def evaluate_refund_scan_verdict(
    row: dict[str, Any],
    scan: dict[str, Any],
    *,
    approved: bool,
    eth_amount_raw: Any,
    eth_address: str,
) -> str | None:
    """#5243: the completed refund-scan verdict under the approval contract —
    None when the refund may proceed, the hold detail when it must not.
    The approval no longer replaces the scan: it covers cap_hit (structural
    uncertainty — the scan can never reach that deep) and match evidence
    sealed strictly before the attestation. A payment sealed after it —
    the restored-backup shape — holds exactly as if unapproved."""
    if approved:
        verdict = scan.get("verdict")
        if verdict in ("clean", "cap_hit"):
            return None
        if verdict == "match" and scan_evidence_covered_by_approval(row, scan):
            return None
    return refund_scan_hold_detail(scan, eth_amount_raw, eth_address)


def release_scan_covered_by_approval(row: dict[str, Any], scan: dict[str, Any]) -> bool:
    """#5243: whether a release-scan verdict is covered by the row's operator
    approval. cap_hit is the pure structural uncertainty the attestation
    exists for — the scan can never reach that deep, so no new evidence
    could ever be produced by re-scanning. match evidence is covered only
    when it sealed strictly before the attestation (the temporally-bound
    contract). Everything else — clean scans never reach this evaluation,
    inconclusive is transient — is never covered."""
    if str(row.get("first_release_scan") or "") != "operator_cleared":
        return False
    if scan.get("verdict") == "cap_hit":
        return True
    return scan.get("verdict") == "match" and scan_evidence_covered_by_approval(row, scan)


async def try_refund_payment_scan(
    rpc_call: Any,
    *,
    wallet: str,
    dest: str,
    amount_wei: int,
    since_ts: int,
    exclude: frozenset[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """#5228: the refund-time ETH payment scan with its failure surface folded
    into a value — (scan, None) on a completed scan, (None, detail) when the
    scan cannot prove anything, so both refund gates carry no try branches of
    their own. The detail text is hold-ready."""
    try:
        head = int(await rpc_call("eth_blockNumber", []), 16)
        scan = await scan_first_release_evidence(
            rpc_call,
            wallet=wallet,
            dest=dest,
            amount_wei=amount_wei,
            since_ts=since_ts,
            exclude=exclude,
            head=head,
        )
        return scan, None
    except _OPS_ERRORS as exc:
        return None, f"refund-time ETH payment scan unreachable — absence unprovable: {exc}"
    # fail closed on any scan fault — an undecidable scan proves nothing either way
    except Exception as exc:  # noqa: BLE001
        return None, f"refund-time ETH payment scan errored — absence unprovable: {exc}"


async def scan_first_release_evidence(
    rpc_call: Any,
    *,
    wallet: str,
    dest: str,
    amount_wei: int | None,
    since_ts: int,
    exclude: frozenset[str],
    head: int,
    max_blocks: int | None = None,
    sale_seal_ts: float | None = None,
) -> dict[str, Any]:
    """#5092: scan the ETH chain for a sealed payment of exactly
    ``amount_wei`` from ``wallet`` to ``dest`` in blocks newer than
    ``since_ts`` — the evidence a first release must rule out before
    signing. ``amount_wei`` of None matches any amount (#5200): the
    withdrawal lane re-prices at release, so exact-amount evidence is
    evaded by any price movement; every legitimate payment is in the
    exclusion set, so what remains unexplained is hold-worthy at any
    amount. The window is time-bounded, not depth-bounded: a payment for
    this row cannot predate the row, so the scan walks back only to the
    row's own horizon — cheap for fresh rows, exactly as deep as the
    uncertainty for restored ones.

    Verdicts:
    - ``match``: a receipt-verified sealed payment exists — HOLD evidence
      (recipient+amount is never adoption-proof, only hold-worthy).
    - ``clean``: the horizon was reached with no match.
    - ``inconclusive``: an RPC failure or an unreadable block — the scan
      cannot prove absence; the caller must fail closed.
    - ``cap_hit``: ``max_blocks`` did not reach the horizon — the row is
      too old for the automatic lane; operator-review posture.
    """
    out: dict[str, Any] = {"verdict": "clean", "tx_hash": None, "scanned": 0}
    if sale_seal_ts is not None and sale_seal_ts > service_start_ts() + _ERA_SKIP_MARGIN_SECS:
        # #5202: the auditor's second sentence — a sale SEALED after the
        # service started cannot have been paid by an earlier run: the sale
        # did not exist while any dead timeline lived. The seal time is the
        # only honest era input — a re-created row's created_at is this
        # instance's write time even when the sale sealed pre-restore (the
        # exact population the scan exists for), so row stamps prove nothing.
        # The seal is chain-consensus time against the host-clock service
        # start: the margin covers cross-node stamp skew, and the restore
        # window (#5092) independently holds everything up to the start, so
        # the boundary population scans either way — the margin only ever
        # costs a shallow walk. Wrong-skipping needs the chain clock ahead
        # of the host by more than the margin plus the seal-to-start gap.
        out["detail"] = "sale sealed after service start — no earlier-run payment possible"
        return out
    cap = max_blocks if max_blocks is not None else _FIRST_RELEASE_SCAN_MAX_BLOCKS
    wallet_l = wallet.lower()
    dest_l = dest.lower()
    lo = max(0, head - cap + 1)
    for num in range(head, lo - 1, -1):
        try:
            block = await _scan_rpc_call(rpc_call, "eth_getBlockByNumber", [hex(num), True])
        # any RPC failure is inconclusive — broad catch deliberate
        except Exception as e:  # noqa: BLE001
            out.update(verdict="inconclusive", detail=f"block {num} fetch failed: {e}")
            return out
        if not block:
            out.update(verdict="inconclusive", detail=f"block {num} unreadable")
            return out
        out["scanned"] += 1
        try:
            block_ts = int(block.get("timestamp") or "0x0", 16)
        except (TypeError, ValueError):
            block_ts = 0
        verdict, evidence = await _block_payment_verdict(rpc_call, block, wallet_l, dest_l, amount_wei, exclude, num)
        if verdict is not None:
            out.update(verdict=verdict, tx_hash=evidence.get("tx_hash"), detail=evidence.get("detail"))
            if verdict == "match" and block_ts:
                # #5243: the evidence seal time rides with the verdict — the
                # approval-coverage check partitions concrete evidence by
                # whether the operator could have looked at it.
                out["evidence_ts"] = block_ts
            return out
        # Blocks walk newest-first: once the block predates the horizon the
        # whole remaining chain does — the scan is complete.
        if block_ts and block_ts < since_ts:
            return out
        # Genesis scanned: the entire chain is covered — nothing exists
        # before block 0, so absence is proven regardless of the horizon.
        if num == 0:
            return out
    out.update(verdict="cap_hit", detail=f"scan reached the {cap}-block cap at block {lo} without reaching the horizon")
    return out
