"""Poll-cycle runtime for the bridge monitor (split from main.py, #1860).

Health checks, block scanning, deposit routing and the run loop — the
methods below are byte-identical moves; ``BridgeMonitor`` inherits them.
"""

import asyncio
import json
import os
import sys
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../../.."))
from aitbc.aitbc_logging import get_logger
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS, ait_to_units, units_to_ait

from .rpc_parse import parse_account_balance
from .storage import (
    BridgeDepositStatus,
    canon_tx_hash,
    count_pending_retry,
    create_deposit,
    fail_stale_manual_pending,
    get_cursor,
    get_deposit,
    get_monitor_state,
    get_stranded_deposits,
    get_submitted_deposits,
    match_outbound_refund,
    reclassify_outbound_releases,
    record_outbound,
    release_sources,
    set_cursor,
    set_monitor_state,
    sum_committed_ait,
    update_deposit,
)

# Same logger name as main.py so journal lines keep their [bridge_monitor.main] tag.
logger = get_logger("bridge_monitor.main")


def _warn_unidentified_send(kind: str, written: bool, tx_hash: str, to_address: str) -> None:
    """Warn once per unidentified send — only on the first ledger write.

    Re-scans after a restart re-see the same txs; ``record_outbound``'s
    INSERT OR IGNORE dedupe reports ``written=False`` for them, so gating
    the warning on it keeps the alert for genuinely new sends without
    re-warning the whole backlog into AITBCJournalWarnings (#4932).
    """
    if kind == "unidentified" and written:
        logger.warning("Outbound send %s -> %s matched nothing (unidentified)", tx_hash, to_address)


class BridgeMonitorRuntime:
    """Poll-cycle runtime mixin for BridgeMonitor — see main.py."""

    if TYPE_CHECKING:
        # Provided by ``BridgeMonitor`` itself (main.py).
        def _rpc_http(self) -> httpx.Client: ...

        _last_post_rejection: str | None
        _float_alert_last: dict[str, float]
        genesis_wallet_address: str
        _inflight_first_seen: dict[str, float]
        _inflight_alerted: set[str]
        inflight_alert_seconds: float

        def process_deposit(self, tx_hash: str, from_address: str, eth_amount: Any, tx_data: str) -> None: ...

        def _payout_account_txs(self, need_nonce: int | None = None, sender: str | None = None) -> list[dict] | None: ...
        def _payout_in_flight(self) -> bool: ...
        def _head_height(self) -> int | None: ...
        def _post_signed_tx(self, transaction: dict) -> str | None: ...
        def _adopt_posted_hash(self, tx_hash: str, posted: str | None, derived: str) -> None: ...
        def _resolve_build_failure(self, tx_hash: str, mark_message: str, **defer_fields: str) -> None: ...
        def _build_signed_transfer(self, to_address: str, amount: Any, deposit_ref: str | None = None) -> dict | None: ...
        def _envelope_tx_hash(self, transaction: dict) -> str: ...
        def _post_rejection_is_nonce_conflict(self) -> bool: ...

    def _fail_orphaned_manual_payouts(self) -> None:
        """Fail stale ``manual-*`` rows stuck in PENDING (#1433).

        Only the admin command advances a manual row out of PENDING; a
        crash mid-command orphans it where no sweep looks — the retry
        queue reads ``pending_retry`` only and a manual row's zero ETH
        amount could never be priced anyway. Restricted to the
        ``manual-%`` prefix: every other 'pending' row belongs to the
        wallet side's own deposit flow and must never be touched here.
        """
        from datetime import UTC, datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(seconds=self.manual_orphan_seconds)).isoformat()
        try:
            failed = fail_stale_manual_pending(cutoff)
            if failed:
                logger.warning("Failed %s orphaned manual payout row(s) stuck in PENDING", failed)
        # orphan sweep containment — a sweep failure must not kill the poll cycle
        except Exception as e:  # noqa: BLE001
            logger.warning("orphaned manual payout sweep failed: %s", e)

    def _check_queue_health(self) -> None:
        """Alert on head-of-line blocking the sweep cannot fix itself.

        Serialization means the oldest SUBMITTED row gates every payout
        queued behind it. A row that sealed-failed without a holding nonce
        proof, or that fails the abandon proof, stays SUBMITTED — without
        an alert here, every later deposit silently queues.
        """
        try:
            submitted = get_submitted_deposits()
            if submitted and self.stuck_payout_blocks > 0:
                head = self._head_height()
                # BRIDGE-MON-ALERT-1 (#1436): a NULL submitted_height (the
                # sign-time /rpc/head fetch failed) is UNKNOWN age, not
                # "now" — falling back to the current head made the row
                # look brand new and suppressed this alert on exactly the
                # rows most likely to be stuck. Unknown reads as oldest.
                oldest_tx, oldest_height = min(
                    ((d["eth_tx_hash"], int(d.get("submitted_height") or 0)) for d in submitted),
                    key=lambda t: t[1],
                )
                if head is not None and head - oldest_height > self.stuck_payout_blocks:
                    # #1706: throttled — the slot stays blocked until an
                    # operator acts, so an unthrottled critical repeated
                    # every poll cycle (~12/hour at the default interval).
                    self._float_alert(
                        "queue_slot_blocked",
                        f"ALERT: payout slot blocked — deposit {oldest_tx} SUBMITTED for "
                        f"{head - oldest_height} blocks (>{self.stuck_payout_blocks}); "
                        f"{len(submitted)} row(s) holding the slot, retry queue cannot drain. "
                        "Release via admin.py abandon-and-resign (nonce passed + unsealed) "
                        "or write-off after review",
                    )
                elif head is not None:
                    # Cleared — let a recurrence alert immediately.
                    self._float_alert_last.pop("queue_slot_blocked", None)
            else:
                self._float_alert_last.pop("queue_slot_blocked", None)
            depth = count_pending_retry()
            if depth >= self.queue_alert_depth:
                self._float_alert(
                    "retry_queue_depth",
                    f"ALERT: {depth} deposits in PENDING_RETRY (>= {self.queue_alert_depth}) — "
                    "check payout float, RPC health, and any blocked SUBMITTED row gating the queue",
                )
            else:
                self._float_alert_last.pop("retry_queue_depth", None)
        # queue health-check containment
        except Exception as e:  # noqa: BLE001
            logger.warning("queue health check failed: %s", e)

    def _check_stranded_deposits(self) -> None:
        """Alert on non-terminal rows older than the horizon that no
        worklist will pick up (#1919 ETH-DEPOSITS-VOCAB-1).

        The block scan never revisits old txs, the retry queue reads only
        ``pending_retry`` and the seal sweep only ``submitted`` — so a row
        flipped to a wallet-vocabulary state (``verified`` by the wallet
        admin route), left in ``pending``/``processing`` by a crash, or
        carrying an unrecognized status is invisible to all of them:
        funds received, never paid, and silent on both sides. Throttled
        per row like the other #1706 alerts; a row's key clears once it
        reaches a terminal or worklist-owned status.
        """
        from datetime import UTC, datetime, timedelta

        try:
            cutoff = (datetime.now(UTC) - timedelta(hours=self.stranded_deposit_hours)).isoformat()
            stranded = get_stranded_deposits(cutoff)
            seen = {d["eth_tx_hash"] for d in stranded}
            for d in stranded:
                tx_hash = d["eth_tx_hash"]
                self._float_alert(
                    f"stranded:{tx_hash}",
                    f"ALERT: deposit {tx_hash} stranded in status '{d.get('status')}' "
                    f"(created {d.get('created_at')}) — older than {self.stranded_deposit_hours}h and "
                    "no worklist owns it; resolve deliberately (admin.py write-off / manual-payout, "
                    "or the wallet-side mint/complete flow). Do NOT pay it automatically — a "
                    "'verified' row's wallet-side TRANSFER may already have landed",
                )
            for key in [k for k in self._float_alert_last if k.startswith("stranded:")]:
                if key.removeprefix("stranded:") not in seen:
                    self._float_alert_last.pop(key, None)
        # stranded-check containment
        except Exception as e:  # noqa: BLE001
            logger.warning("stranded deposit check failed: %s", e)

    def _payout_wallet_balance(self) -> int | None:
        """Payout account balance in units from the local RPC."""
        try:
            import httpx

            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/account/{self.genesis_wallet_address}", timeout=5)
            if resp.status_code == 200:
                balance = parse_account_balance(resp.json())
                if balance is None:
                    # #3041: malformed ≠ balance 0 — report unreadable so
                    # the cap/float checks take their "balance unknown"
                    # path instead of treating a lie as an empty float.
                    logger.warning(
                        "payout balance fetch returned malformed payload for %s",
                        self.genesis_wallet_address,
                    )
                return balance
        except (httpx.HTTPError, AttributeError, TypeError, ValueError) as e:
            logger.warning("payout balance fetch failed: %s", e)
        return None

    def _first_sight_cap_gate(self, tx_hash: str, ait_amount: Decimal, eth_usd: object, ait_usd: object) -> bool:
        """First-sight payout-cap gate. True → the deposit is resolved
        (FAILED on "exceeds", deferred on "unknown") and the caller returns.

        "exceeds" is a policy breach, not a retryable failure — the operator
        tops up and manual-pays (uncapped, deliberately) or refunds.
        "unknown" (#4381: balance unreadable, no absolute cap) defers to
        PENDING_RETRY without consuming retry budget — paying now would
        spend the float uncapped; ``_check_float`` pages on the loss."""
        verdict, why = self._exceeds_payout_cap(ait_amount, exclude_tx_hash=tx_hash)
        if verdict == "exceeds":
            # #5062: never terminal. The protection property of the cap —
            # an over-cap payout never executes automatically — is identical
            # under deferral, while terminal failure buys zero safety and
            # strands customer money even after the float is topped up.
            # The deposit waits priced and re-evaluates every pass; the
            # operator attention is the one-shot critical alert here plus
            # the aggregate queue-depth / low-float / stuck-row alerts.
            # Deliberate resolution stays the operator's: top up and let it
            # complete, manual-payout, refund, or write-off.
            logger.critical(
                "ALERT: deposit %s payout exceeds per-deposit cap: %s — deferred, not failed; "
                "completes once the float covers it, or top up and manual-payout, or refund",
                tx_hash,
                why,
            )
            self._defer_for_slot(
                tx_hash,
                reason=f"payout exceeds per-deposit cap: {why}",
                ait_amount=str(ait_amount),
                eth_usd_price=str(eth_usd) if eth_usd else "",
                ait_usd_price=str(ait_usd) if ait_usd else "",
            )
            return True
        if verdict == "unknown":
            self._defer_for_slot(
                tx_hash,
                reason=f"payout cap unevaluated: {why}",
                ait_amount=str(ait_amount),
                eth_usd_price=str(eth_usd) if eth_usd else "",
                ait_usd_price=str(ait_usd) if ait_usd else "",
            )
            return True
        return False

    def _retry_cap_gate(self, tx_hash: str, ait_amount: Decimal, row_position: tuple[str, str] | None = None) -> bool:
        """Retry-path payout-cap gate — same verdicts as
        ``_first_sight_cap_gate``; "exceeds" fails the PENDING_RETRY row,
        "unknown" defers it without spending retry budget (#4381).

        ``manual-*`` rows are exempt from the cap itself (#5029): a manual
        payout is the deliberately-uncapped remedy for an over-cap deposit,
        so re-applying the cap after an abandon fails the very row the
        operator issued to beat it. Uncapped is not unbacked — the float
        must still cover the amount, and an unreadable or short float
        defers (never fails) the operator's deliberate payout.

        ``row_position`` makes the committed sum FIFO-aware (#5024): rows
        younger than the one being retried are behind it in line and must
        not fail it — without this a deposit that already passed the cap
        at first sight could be killed terminally by later arrivals while
        the float covers them all."""
        if tx_hash.startswith("manual-"):
            return self._manual_retry_balance_gate(tx_hash, ait_amount)
        verdict, why = self._exceeds_payout_cap(ait_amount, exclude_tx_hash=tx_hash, row_position=row_position)
        if verdict == "exceeds":
            # #5062: same deferral semantics as first sight — the row was
            # already alerted at detection (or is covered by the aggregate
            # low-float alert when the cap tightened because the float
            # drained), so this re-deferral stays quiet.
            self._defer_for_slot(tx_hash, reason=f"payout exceeds per-deposit cap: {why}")
            return True
        if verdict == "unknown":
            self._defer_for_slot(tx_hash, reason=f"payout cap unevaluated: {why}")
            return True
        return False

    def _manual_retry_balance_gate(self, tx_hash: str, ait_amount: Decimal) -> bool:
        """Coverage-only gate for a manual payout retry (#5029).

        The cap is policy for automated deposits; the operator sizing a
        manual payout IS the policy. What remains is physics: the float
        must cover amount + one fee headroom on the committed-aware
        available balance, or the signed envelope reverts on-chain and
        burns a nonce and fee for nothing. Both shortfall and an
        unreadable balance defer without spending retry budget — a topped-up
        float re-attempts next pass, and the low-float / balance-visibility
        alerts already page for both causes. Terminal failure stays the
        operator's deliberate write-off, never the sweep's verdict on a
        payout the operator sized themselves.
        """
        balance = self._payout_wallet_balance()
        if balance is None:
            self._defer_for_slot(tx_hash, reason="manual payout retry: balance unknown — coverage unevaluated")
            return True
        committed_units = ait_to_units(
            sum_committed_ait(
                exclude_tx_hash=tx_hash,
                shared_mint_account=self.shared_mint_account,
                # #5062: execution validation reads in-motion exposure only,
                # same as admission — envelope-less waiting rows draw nothing
                # while this payout is the one in flight (nonce serialization).
                count_in_motion_only=True,
            )
        )
        available = max(0, balance - committed_units - DEFAULT_TX_FEE_UNITS)
        if Decimal(ait_to_units(ait_amount)) > available:
            self._defer_for_slot(
                tx_hash,
                reason=(
                    f"manual payout retry: float does not cover {ait_amount} AIT "
                    f"(available {available} units) — awaiting top-up"
                ),
            )
            return True
        return False

    def _defer_for_slot(
        self,
        tx_hash: str,
        reason: str = "queued behind unsealed payout (nonce serialization)",
        expected_owner: str | None = None,
        # arbitrary row-field extras (ait_amount, price snapshots) — typed
        # wide so the **-unpack into update_deposit's typed kwargs checks.
        # (Surfaced by the #5062 extraction: main.py files are mypy-excluded
        # repo-wide, so this signature was never typechecked before.)
        **fields: Any,
    ) -> None:
        """Queue a deposit behind the in-flight payout without spending its
        retry budget — waiting for the slot is serialization, not failure.
        Extra fields (e.g. the just-computed ait_amount) are kept so the
        retry path does not have to recompute them."""
        from datetime import UTC, datetime, timedelta

        delay = max(30.0, float(self.poll_interval))
        next_retry = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
        logger.info("Deposit %s deferred — %s; retry once it clears", tx_hash, reason)
        update_deposit(
            tx_hash,
            status=BridgeDepositStatus.PENDING_RETRY,
            error_message=reason,
            next_retry_at=next_retry,
            expected_statuses={BridgeDepositStatus.PENDING, BridgeDepositStatus.PENDING_RETRY},
            expected_owner=expected_owner,
            **fields,
        )

    def _exceeds_payout_cap(
        self,
        ait_amount: Decimal,
        *,
        exclude_tx_hash: str | None = None,
        row_position: tuple[str, str] | None = None,
    ) -> tuple[str, str]:
        """Payout-cap verdict for one deposit: ``("exceeds", why)``,
        ``("unknown", why)`` or ``("ok", "")``.

        "exceeds" — the payout is over the cap → the caller fails the
        deposit (policy breach; operator tops up and manual-pays uncapped,
        or refunds). "unknown" — the balance read failed and no absolute
        BRIDGE_MAX_PAYOUT_AIT bounds the payout, so the fraction cap cannot
        be evaluated → the caller defers to PENDING_RETRY (#4381: paying
        with no cap at all was the #3072-class fail-open). "ok" — within
        cap, or bounded by the absolute ceiling alone while the balance is
        unreadable.

        The cap is the stricter of BRIDGE_MAX_PAYOUT_FRACTION of the
        *available* float — balance minus AIT already committed to
        non-terminal payouts (``exclude_tx_hash`` drops the row being
        evaluated so a retry does not double-count itself) minus one
        tx-fee headroom — and the absolute BRIDGE_MAX_PAYOUT_AIT. Without
        the committed term two ~fraction-sized payouts both pass while the
        first envelope is still unsealed and the float is not there for
        both (#2828). ``_check_float`` alerts on balance visibility loss.
        """
        # is_finite() is belt-and-braces: __init__ rejects non-finite env
        # values, but a programmatically-set cap must not reach ait_to_units
        # either — Decimal('Infinity') raises OverflowError there, which the
        # deposit path would retry to FAILED (#2822).
        abs_cap = (
            Decimal(ait_to_units(self.max_payout_ait))
            if self.max_payout_ait is not None and self.max_payout_ait.is_finite()
            else None
        )
        balance = self._payout_wallet_balance()
        if balance is None:
            amount_units = Decimal(ait_to_units(ait_amount))
            if abs_cap is not None:
                # The fraction cap needs the balance; the absolute ceiling
                # does not. Over it → exceeds; under it the payout stays
                # bounded → ok.
                if amount_units > abs_cap:
                    return "exceeds", (
                        f"{ait_amount} AIT > payout cap {units_to_ait(abs_cap)} AIT (BRIDGE_MAX_PAYOUT_AIT; balance unknown)"
                    )
                return "ok", ""
            return "unknown", "balance unknown — fraction cap unevaluated, no absolute cap set"
        committed_units = ait_to_units(
            sum_committed_ait(
                exclude_tx_hash=exclude_tx_hash,
                shared_mint_account=self.shared_mint_account,
                row_position=row_position,
                # #5062: admission control reads only what is in motion —
                # an envelope-less waiting row cannot execute right now and
                # must not reserve the float against rows that can.
                count_in_motion_only=True,
            )
        )
        available = max(0, balance - committed_units - DEFAULT_TX_FEE_UNITS)
        cap = Decimal(available) * self.max_payout_fraction
        origin = f"{self.max_payout_fraction} of available float"
        if abs_cap is not None and abs_cap < cap:
            cap, origin = abs_cap, "BRIDGE_MAX_PAYOUT_AIT"
        if Decimal(ait_to_units(ait_amount)) > cap:
            return "exceeds", (
                f"{ait_amount} AIT > payout cap {units_to_ait(cap)} AIT "
                f"({origin}; float {units_to_ait(balance)} AIT, "
                f"{units_to_ait(committed_units)} AIT committed)"
            )
        return "ok", ""

    def _float_alert(self, key: str, message: str) -> None:
        """Emit a CRITICAL alert at most once per float_alert_interval."""
        now = time.monotonic()
        # a never-alerted key always fires (monotonic() is non-negative, so
        # the old get-default arithmetic was exactly "last is None") — the
        # explicit form types cleanly; behaviour is identical.
        last = self._float_alert_last.get(key)
        if last is None or now - last >= self.float_alert_interval:
            logger.critical(message)
            self._float_alert_last[key] = now

    def _check_float(self) -> None:
        """Alert (throttled) when the payout wallet is running dry — or when
        its balance cannot be read at all (#4381: an unreadable balance
        leaves the fraction cap unevaluatable and defers every payout, so
        the visibility loss itself must page).

        The committed sum matters: non-terminal rows (submitted envelopes
        that may still seal, queued payouts yet to send) already own part of
        the balance, so the *available* float is what can pay the next
        deposit — not the raw account figure."""
        balance = self._payout_wallet_balance()
        if balance is not None:
            committed = ait_to_units(sum_committed_ait(shared_mint_account=self.shared_mint_account))
            available = max(0, balance - committed)
            if available < self.low_float_units:
                self._float_alert(
                    "ait_float",
                    f"ALERT: bridge payout float low — {available} units free of {balance} "
                    f"({committed} committed to unsealed/queued payouts, threshold {self.low_float_units}); "
                    "deposits will pile up in PENDING_RETRY",
                )
            else:
                self._float_alert_last.pop("ait_float", None)
            self._float_alert_last.pop("ait_balance_unknown", None)
        else:
            # #4381: the balance read failed — the fraction cap is
            # unevaluatable and payouts defer. That is a visibility loss,
            # not a quiet state: alert (throttled) until it recovers.
            self._float_alert(
                "ait_balance_unknown",
                "ALERT: bridge payout wallet balance unreadable — "
                "fraction cap unevaluated and payouts deferred to PENDING_RETRY; "
                "check the account RPC endpoint",
            )
        try:
            wei = int(self.eth_rpc.get_balance(self.bridge_eth_address).get("wei", 0))
            eth = Decimal(wei) / Decimal(10**18)
            if eth < self.low_float_eth:
                self._float_alert(
                    "eth_float",
                    f"ALERT: bridge ETH float low — {eth.normalize()} ETH (< {self.low_float_eth}); cannot cover refund/withdrawal gas",
                )
            else:
                self._float_alert_last.pop("eth_float", None)
        # float-check containment
        except Exception as e:  # noqa: BLE001
            logger.warning("ETH float check failed: %s", e)

    def _record_outbound(self, w3, tx, block_num: int) -> bool:
        """Ledger a send *from* the bridge wallet into bridge_outbound (B13).

        Returns False when ledgering failed — #5066: the scan cursor must
        hold so the leg is retried on the next poll instead of dropped from
        the ledger for good.

        Kind, by strongest evidence first: the tx hash itself appearing in
        the wallet's release-leg tables -> ``withdrawal``; ``to`` the
        depositor of a terminal unpaid deposit, bounded by that deposit's
        amount -> ``refund`` (matched_deposit_tx set); ``to`` a funding
        source -> ``withdrawal`` (float return); a send to
        the wallet itself -> ``self_send`` (only gas is lost — the value
        returns, so it must not count as outbound). Anything else is
        ``unidentified`` — the reconcile reads that as untrusted.
        A receipt failure records the row ungassed rather than losing the
        leg; ``record_outbound`` dedupes on tx_hash so re-scans are safe.
        """
        tx_hash = ""
        try:
            tx_hash = canon_tx_hash(tx.hash.hex())
            self._record_outbound_leg(w3, tx, tx_hash, block_num)
            return True
        # Containment boundary (#5023): a failure ledgering one outbound leg
        # (overflow, locked db, malformed receipt) must never escape into
        # the scan loop — an unhandled raise here used to abort
        # poll_ethereum before the cursor moved, so every later poll re-hit
        # the same block and the deposit scan stopped for good. The leg is
        # evidence, not deposit-critical: contain, alert, and mark the
        # reconcile pass uncertain — it cannot account a leg it never saw.
        except Exception as e:  # noqa: BLE001
            # #5066: no reconcile-uncertain marking here anymore — the cursor
            # now holds over a failed leg, so a window that completes at all
            # has every leg accounted; a persisted degraded flag would ride
            # the carry into the retry pass and falsely degrade a window
            # that in fact recovered.
            key = tx_hash or f"block{block_num}"
            self._float_alert(
                f"outbound_record:{key}",
                f"ALERT: outbound ledgering failed for {tx_hash or 'a send'} in block {block_num}: {e} — "
                "the leg is missing from bridge_outbound; the scan cursor holds and retries next poll",
            )
            return False

    def _record_outbound_leg(self, w3, tx, tx_hash: str, block_num: int) -> None:
        """The leg-ledgering body of ``_record_outbound``, run inside its
        containment boundary."""
        to_address = (tx.get("to") or "").lower()
        value_wei = int(tx.get("value", 0) or 0)
        gas_wei: int | None = None
        note: str | None = None
        moved: bool | None = None
        try:
            receipt = w3.eth.get_transaction_receipt(tx.hash)
            if receipt is not None:
                gas_wei = int(receipt["gasUsed"]) * int(receipt["effectiveGasPrice"])
                moved = int(receipt.get("status", 1)) != 0
                if not moved:
                    note = f"tx failed — gas burned, intended {value_wei} wei not moved"
                    value_wei = 0  # a reverted send moves no value; only gas is outbound
        # receipt probe: an unreadable receipt must not blank the row
        except Exception as e:  # noqa: BLE001
            note = f"receipt unavailable: {e}"

        matched: str | None = None
        release_source = release_sources().get(canon_tx_hash(tx_hash))
        if release_source is not None:
            kind = "withdrawal"
            if release_source:
                note = "; ".join(x for x in (note, release_source) if x)
        elif to_address == self.bridge_eth_address:
            kind = "self_send"
        elif (matched := match_outbound_refund(to_address, value_wei)) is not None:
            kind = "refund"
        elif to_address in self.funding_sources:
            kind = "withdrawal"
            note = (note + "; " if note else "") + "float return to funding source"
        else:
            kind = "unidentified"
        written = record_outbound(
            tx_hash, to_address, value_wei, block_num, kind, gas_wei, matched_deposit_tx=matched, note=note
        )
        _warn_unidentified_send(kind, written, tx_hash, to_address)
        self._recon_add_outbound(tx_hash, kind, value_wei, gas_wei, moved, block_num)
        if written:
            logger.info("Outbound %s recorded: %s -> %s", kind, tx_hash, to_address)

    def _recon_add_outbound(
        self, tx_hash: str, kind: str, value_wei: int, gas_wei: int | None, moved: bool | None, block_num: int | None = None
    ) -> None:
        """Account one outbound send for the range reconcile (#3702, #5026).

        Uses the post-receipt values: a reverted send moved no value
        (``moved`` False), a self-send's value returns so only its gas is
        outbound. An unreadable receipt (``gas_wei``/``moved`` None) leaves
        the entry pending — retried at the next reconcile attempt rather
        than guessing. Entries key on the tx hash: rescans are idempotent.
        """
        if not self._recon_active:
            return
        if block_num is not None and block_num < self._recon_since_block:
            # #5065: an outbound leg in a block before the window start is
            # already inside the starting balance — accounting it again
            # fabricates a surplus of exactly the leg's value.
            return
        h = canon_tx_hash(tx_hash)
        entry = self._recon_txs.get(h)
        if entry is not None and entry.get("moved") is not None and entry.get("gas") is not None:
            return  # fully accounted — idempotent rescan skip
        self._recon_txs[h] = {"dir": "out", "value": int(value_wei), "kind": kind, "gas": gas_wei, "moved": moved}
        self._recon_persist()

    def _eth_balance_at(self, w3: Any, block_num: int) -> int | None:
        """Bridge ETH balance (wei) as of ``block_num``, or None on failure."""
        try:
            from web3 import Web3

            addr = Web3.to_checksum_address(self.bridge_eth_address)
            return int(w3.eth.get_balance(addr, block_num))
        # reconcile probe boundary — skip, never guess
        except Exception as e:  # noqa: BLE001
            logger.warning("ETH balance-at-block %s read failed: %s", block_num, e)
            return None

    _RECON_CARRY_KEY = "eth_recon_carry_v1"

    def _recon_load_carry(self) -> dict | None:
        """Read the persisted reconcile window (#5026), or None when absent
        or unreadable. Corruption is logged and treated as absent — the
        window simply re-arms, no worse than the pre-#5026 per-poll shape."""
        raw = get_monitor_state(self._RECON_CARRY_KEY)
        if not raw:
            return None
        try:
            carry = json.loads(raw)
            if not isinstance(carry, dict) or not isinstance(carry.get("since_block"), int):
                raise ValueError("carry shape")
            carry.setdefault("txs", {})
            carry.setdefault("uncertain", False)
            return carry
        except Exception as e:  # noqa: BLE001
            logger.warning("recon carry unreadable (%s) — re-arming the window fresh", e)
            return None

    def _recon_persist(self) -> None:
        """Persist the in-memory reconcile window. Runs at arm time, after
        every accounting change and at every reconcile decision point, so a
        crash can lose at most the cursor advance — rescanning re-accounts
        idempotently (#5026)."""
        carry = {
            "since_block": self._recon_since_block,
            "start_balance_wei": self._recon_start_balance,
            "txs": self._recon_txs,
            "uncertain": bool(self._recon_uncertain),
        }
        try:
            set_monitor_state(self._RECON_CARRY_KEY, json.dumps(carry))
        # persistence failure must not break the scan
        except Exception as e:  # noqa: BLE001
            logger.warning("recon carry persist failed: %s", e)

    def _recon_begin(self, w3: Any, start_block: int) -> None:
        """Arm or resume the balance-delta reconcile window (#3702, #5026).

        The window [since_block-1, end]: the balance delta across it must
        equal the value the scan accounted for. Any surplus is ETH that
        arrived without a top-level transaction — an internal transfer
        from a contract wallet the scan cannot see.

        #5026: the window is a persistent carry, not a per-poll affair —
        it survives incomplete scans and failed probe reads until it was
        REALLY checked, because the next window's starting balance would
        already contain the unexplained ETH and hide it for good. A
        carried window resumes exactly where it was; only with no carry
        does a fresh window arm at start_block.
        """
        self._recon_active = False
        self._recon_uncertain = False
        self._recon_txs = {}
        self._recon_start_balance = None
        self._recon_since_block = start_block
        carry = self._recon_load_carry()
        if carry is not None:
            self._recon_since_block = carry["since_block"]
            self._recon_start_balance = carry.get("start_balance_wei")
            self._recon_txs = dict(carry.get("txs") or {})
            self._recon_uncertain = bool(carry.get("uncertain"))
            self._recon_active = True
            return
        if start_block <= 0:
            return  # no prior state at genesis — same as pre-#5026
        self._recon_start_balance = self._eth_balance_at(w3, start_block - 1)
        # the start read may have failed — arm anyway: the read is retried
        # at every reconcile attempt (state at height is historical), and
        # dropping the window is exactly the blindness #5026 fixes
        self._recon_active = True
        self._recon_persist()

    def _recon_add_inflow(self, w3: Any, tx: Any, value_wei: int, block_num: int | None = None) -> None:
        """Account one top-level inflow to the bridge for the reconcile.

        Only successful receipts count — a reverted deposit tx moves no
        value. Entries key on the tx hash so a rescanned block never
        double-counts (#5026): an already-resolved entry is skipped, an
        unresolved one retries its receipt here and at reconcile time —
        receipts are immutable chain state, a hiccup always resolves.
        """
        if not self._recon_active:
            return
        if block_num is not None and block_num < self._recon_since_block:
            # #5065: blocks before the window start are already inside the
            # starting balance — accounting them again fabricates movement.
            return
        tx_hash = canon_tx_hash(tx.hash.hex())
        entry = self._recon_txs.get(tx_hash)
        if entry is not None and entry.get("moved") is not None:
            return  # fully accounted — idempotent rescan skip
        if entry is None:
            entry = {"dir": "in", "value": int(value_wei), "kind": None, "gas": None, "moved": None}
            self._recon_txs[tx_hash] = entry
        try:
            receipt = w3.eth.get_transaction_receipt(tx.hash)
        # unresolved, not zero — retried at the next reconcile attempt
        except Exception:  # noqa: BLE001
            self._recon_persist()
            return
        if receipt is None:
            self._recon_persist()
            return
        entry["moved"] = int(receipt.get("status", 1)) != 0
        self._recon_persist()

    def _recon_retry_pending(self, w3: Any) -> None:
        """Re-read receipts for entries whose first read failed (#5026).

        Receipts are immutable chain state — a hiccup always resolves on a
        later attempt, which is exactly what makes a one-off RPC failure
        recoverable instead of permanently blinding the window."""
        changed = False
        for h, entry in self._recon_txs.items():
            resolved = entry.get("moved") is not None and (entry.get("dir") == "in" or entry.get("gas") is not None)
            if resolved:
                continue
            try:
                receipt = w3.eth.get_transaction_receipt(h)
            # still unreadable; stays pending
            except Exception:  # noqa: BLE001
                continue
            if receipt is None:
                continue
            entry["moved"] = int(receipt.get("status", 1)) != 0
            if entry.get("dir") == "out":
                entry["gas"] = int(receipt["gasUsed"]) * int(receipt["effectiveGasPrice"])
                if not entry["moved"]:
                    entry["value"] = 0  # reverted — nothing moved, only gas burned
            changed = True
        if changed:
            self._recon_persist()

    def _reconcile_eth_range(self, w3: Any, end_block: int) -> None:
        """Compare the bridge balance delta over the carried window with
        what the scan accounted for; alert on unexplained surplus (#3702).

        #5026: the window carries forward until it was REALLY checked. Any
        incomplete input — start or end balance unreadable, receipts still
        pending — persists the carry and returns in silence: the next
        completed scan retries everything (state at height and receipts
        are historical, so hiccups always resolve). Only a fully clean
        check alerts and checkpoints the next window fresh, so every
        distinct surplus is reported — no single-key throttle can collapse
        consecutive findings into the first one.

        ``actual_delta - expected`` > 0 means value arrived that no
        top-level transaction explains — an internal transfer (Safe,
        ERC-4337, batch sender) the block scan is blind to. A deficit is
        logged only: unaccounted outbound gas estimation noise. A window
        degraded by an outbound-ledgering containment failure (#5023)
        still reconciles best-effort: missing outbound legs skew the
        result toward deficit, never toward a phantom surplus, and the
        containment already fired its own alert.
        """
        try:
            if not self._recon_active:
                return
            if end_block < self._recon_since_block:
                # #5065: a pass ending before the carried window start must
                # never compare — the end balance would be read at a height
                # BEFORE the start balance, and net outflow in between (a
                # legitimate payout) reads as phantom balance growth.
                self._recon_persist()
                return
            if self._recon_start_balance is None:
                bal = self._eth_balance_at(w3, self._recon_since_block - 1)
                if bal is not None:
                    self._recon_start_balance = bal
                    self._recon_persist()
            self._recon_retry_pending(w3)
            bal_end = self._eth_balance_at(w3, end_block)
            pending = any(
                e.get("moved") is None or (e.get("dir") == "out" and e.get("gas") is None) for e in self._recon_txs.values()
            )
            if self._recon_start_balance is None or bal_end is None or pending:
                # window not really checked — carry it forward unchecked
                # rather than re-arming over the unexplained ETH (#5026)
                self._recon_persist()
                return
            inflow = sum(e["value"] for e in self._recon_txs.values() if e.get("dir") == "in" and e.get("moved"))
            outflow = sum(
                e["value"] for e in self._recon_txs.values() if e.get("dir") == "out" and e.get("kind") != "self_send"
            )
            gas = sum(e["gas"] or 0 for e in self._recon_txs.values() if e.get("dir") == "out")
            expected = inflow - outflow - gas
            unexplained = (bal_end - self._recon_start_balance) - expected
            degraded_note = (
                " (window degraded by an outbound-ledgering failure — true surplus may be larger)"
                if self._recon_uncertain
                else ""
            )
            if unexplained > 0:
                # no throttle key: the checkpoint below absorbs this surplus
                # into the next window's starting balance, so it can never
                # alert twice — and two transfers in consecutive ranges both
                # report (#5026)
                logger.critical(
                    "ALERT: bridge ETH balance grew %s wei over blocks %s..%s beyond every scanned "
                    "top-level transaction — an internal/contract-wallet transfer "
                    "reached the bridge invisibly (#3702); reconcile the deposit "
                    "by hand (trace the range or inspect the balance delta)%s",
                    unexplained,
                    self._recon_since_block - 1,
                    end_block,
                    degraded_note,
                )
            elif unexplained < 0:
                logger.warning(
                    "bridge ETH reconcile deficit %s wei over blocks %s..%s "
                    "(in=%s out=%s gas=%s) — unledgered outbound or accounting gap%s",
                    -unexplained,
                    self._recon_since_block - 1,
                    end_block,
                    inflow,
                    outflow,
                    gas,
                    degraded_note,
                )
            # checkpoint: the window is REALLY checked — the next one starts
            # fresh right after end_block with the balance just read, so the
            # unexplained ETH can never hide inside a later starting balance
            self._recon_since_block = end_block + 1
            self._recon_start_balance = bal_end
            self._recon_txs = {}
            self._recon_uncertain = False
            self._recon_persist()
        # reconcile containment — never break the poll
        except Exception as e:  # noqa: BLE001
            logger.warning("ETH range reconcile failed: %s", e)
        finally:
            self._recon_active = False

    def _watch_eth_head(self, latest_block: int) -> None:
        """Alert when the connected ETH endpoint stops serving new heads.

        A stale backend (a load-balanced pool member behind in sync) answers
        requests fine but never advances its head — deposits seal on the
        real chain while the scan range stays frozen, and no exception ever
        fires to explain the silence. A restart "fixes" it only because the
        fresh connection lands on a different backend. Throttled like the
        float alerts; clears as soon as the head moves again.
        """
        now = time.monotonic()
        if self._last_eth_head is None or latest_block > self._last_eth_head:
            self._last_eth_head = latest_block
            self._eth_head_stall_since = now
            self._float_alert_last.pop("eth_head_stall", None)
            return
        since = self._eth_head_stall_since if self._eth_head_stall_since is not None else now
        if now - since >= self.head_stall_seconds:
            self._float_alert(
                "eth_head_stall",
                f"ALERT: ETH head stuck at {latest_block} for {int(now - since)}s — endpoint is "
                "likely serving stale state; deposits sealing on-chain are not being scanned",
            )

    def poll_ethereum(self) -> None:
        """Poll Ethereum for new transactions to bridge address."""
        try:
            self._check_float()
            w3 = self.eth_rpc._get_web3()
            # Only pay for deposits buried by BRIDGE_CONFIRMATIONS blocks —
            # a reorg of an unconfirmed deposit must never have been paid.
            latest_block = max(0, w3.eth.block_number - self.confirmations)
            self._poll_fail_streak = 0  # RPC answered — endpoint is live
            # Poll recovered — a later outage alerts immediately, not on the
            # throttle's remaining interval (#1706).
            self._float_alert_last.pop("eth_poll_failures", None)
            self._watch_eth_head(latest_block)
            logger.debug("Latest confirmed block: %s", latest_block)

            # Use persistent cursor; bootstrap from latest_block - 10 on first run
            cursor = get_cursor("last_processed_block")
            if cursor is not None and cursor > latest_block:
                # #4050: a cursor ahead of the confirmed head means the
                # endpoint is serving a different or reset chain (anvil
                # restart, wrong RPC, deep reorg) — on a healthy chain the
                # cursor can never pass latest_block. The old code fell into
                # "no new blocks" and stalled silently forever. Alert and
                # re-bootstrap the scan tail; tx-hash dedup makes the
                # rescan idempotent, and the cursor only re-advances after
                # each block is fully processed.
                self._float_alert(
                    "eth_cursor_ahead",
                    f"ALERT: bridge cursor {cursor} is ahead of confirmed head {latest_block} — "
                    "endpoint is serving a different or reset chain; rescanning tail",
                )
                logger.critical(
                    "Bridge cursor %s ahead of confirmed head %s — rescanning from %s",
                    cursor,
                    latest_block,
                    max(0, latest_block - 10),
                )
                start_block = max(0, latest_block - 10)
            elif cursor is not None:
                self._float_alert_last.pop("eth_cursor_ahead", None)
                start_block = cursor + 1
            else:
                start_block = max(0, latest_block - 10)

            if start_block > latest_block:
                logger.debug("No new blocks since cursor (%s)", start_block - 1)
                return

            self._scan_block_range(w3, start_block, latest_block)
        # poll containment — failures streak-count toward the alert
        except Exception as e:  # noqa: BLE001
            self._poll_fail_streak += 1
            if self._poll_fail_streak >= 3:
                # #1706: throttled — while the RPC stays down this fired on
                # every failed poll; the streak count keeps climbing in the
                # message so each hourly reminder shows the damage.
                self._float_alert(
                    "eth_poll_failures",
                    f"ALERT: Ethereum poll failed {self._poll_fail_streak} consecutive times — "
                    f"deposits are NOT being scanned: {e}",
                )
            else:
                logger.error("Error polling Ethereum (%s consecutive): %s", self._poll_fail_streak, e)

    def _scan_block_range(self, w3: Any, start_block: int, latest_block: int) -> None:
        """Scan blocks start..latest, advancing the cursor per fully-processed
        block. Bounded by cycle_timeout so a dribbling endpoint cannot pin
        the payout sweep in silence; a breach holds the cursor."""
        # Bound the scan: each get_block has a per-request timeout, but
        # a large catch-up range (or a dribbling endpoint resetting the
        # inter-byte timer) can otherwise pin the whole cycle — and the
        # payout sweep with it — in silence. A breach keeps the cursor
        # on the last fully processed block; the next poll resumes.
        scan_deadline = time.monotonic() + self.cycle_timeout
        self._recon_begin(w3, start_block)
        scan_completed = True
        for block_num in range(start_block, latest_block + 1):
            if time.monotonic() > scan_deadline:
                logger.critical(
                    "ALERT: poll scan exceeded %ss at block %s of %s — cursor held at %s, remainder next cycle",
                    self.cycle_timeout,
                    block_num,
                    latest_block,
                    block_num - 1,
                )
                scan_completed = False
                break
            block = w3.eth.get_block(block_num, full_transactions=True)
            if not block or not block.get("transactions"):
                set_cursor("last_processed_block", block_num)
                continue
            block_ok = True
            for tx in block["transactions"]:
                if not self._handle_block_tx(w3, tx, block_num):
                    block_ok = False
            # Advance cursor only after every deposit in this block is
            # in a terminal or PENDING_RETRY state (or was skipped) and
            # every outbound leg is ledgered (#5066).
            if not block_ok:
                # A deposit in this block has no ledger row and was not
                # queued — or an outbound leg is missing (#5066) — hold
                # the cursor so the next poll rescans the whole block
                # instead of losing the evidence silently.
                scan_completed = False
                break
            set_cursor("last_processed_block", block_num)
        if scan_completed:
            self._reconcile_eth_range(w3, latest_block)
        else:
            # Held cursor → the remainder rescans next poll. The carried
            # window persists with everything accounted so far (#5026):
            # entries key on tx hashes, so the rescan is idempotent and
            # nothing double-counts. The in-memory mirror simply reloads
            # from the carry at the next _recon_begin.
            self._recon_active = False

    def _handle_block_tx(self, w3: Any, tx: Any, block_num: int) -> bool:
        """Route one transaction: outbound ledgering, funding rows, dust
        FAILED rows, or full deposit processing. False means the deposit
        could not be processed OR queued — or an outbound leg failed to
        ledger (#5066) — the block cursor must hold."""
        from_address = tx.get("from", "")
        if from_address and from_address.lower() == self.bridge_eth_address:
            # The bridge's own outbound sends are never deposits —
            # otherwise the wallet key holder could mint AIT
            # payouts for the price of gas. They are ledgered as
            # bridge_outbound rows (B13): amount-bounded refund
            # evidence for a terminal unpaid deposit, release-leg
            # or funding return as withdrawal, anything else unidentified.
            return self._record_outbound(w3, tx, block_num)
        to_address = tx.get("to", "")
        if not (to_address and to_address.lower() == self.bridge_eth_address):
            return True
        value = tx.get("value", 0)
        eth_amount = Decimal(value) / Decimal(10**18)
        tx_hash = canon_tx_hash(tx.hash.hex())
        self._recon_add_inflow(w3, tx, int(value or 0), block_num)
        if from_address.lower() in self.funding_sources:
            if create_deposit(
                tx_hash,
                from_address,
                str(eth_amount),
                "",
                status=BridgeDepositStatus.FUNDING,
                deposit_address=self.bridge_eth_address,
            ):
                logger.info("Operator funding recorded: %s from %s, amount: %s ETH", tx_hash, from_address, eth_amount)
            return True
        tx_data = tx.get("input", "0x")
        # An EXCHANGE_DEPOSIT tag is explicit user intent and
        # costs no payout — it bypasses the dust floor and
        # reaches the prepay lane at any amount.
        exchange_tag = (
            self._parse_exchange_deposit_tag(tx_data)
            if os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() == "true"
            else None
        )
        if eth_amount < self.min_eth_deposit and exchange_tag is None:
            self._record_dust_deposit(tx_hash, from_address, eth_amount, tx.get("input", "0x"))
            return True
        logger.info("Found deposit: %s from %s, amount: %s ETH", tx_hash, from_address, eth_amount)
        return self._safe_process_deposit(tx_hash, from_address, eth_amount, tx_data, block_num)

    def _record_dust_deposit(self, tx_hash: str, from_address: str, eth_amount: Decimal, tx_input: str) -> None:
        """Dust is still an inflow — record it so the ledger (and the payout
        audit) accounts for every wei that reached the bridge wallet.
        FAILED is terminal: an operator resolves it deliberately (refund /
        write-off), never paid."""
        if create_deposit(
            tx_hash,
            from_address,
            str(eth_amount),
            self.parse_ait_recipient(tx_input) or "",
            deposit_address=self.bridge_eth_address,
        ):
            update_deposit(
                tx_hash,
                status=BridgeDepositStatus.FAILED,
                error_message=(
                    f"below MIN_ETH_DEPOSIT {self.min_eth_deposit} — dust inflow; resolve deliberately (refund or write-off)"
                ),
            )
            logger.info(
                "Sub-minimum deposit %s recorded as FAILED (%s ETH < %s)",
                tx_hash,
                eth_amount,
                self.min_eth_deposit,
            )

    def _safe_process_deposit(
        self, tx_hash: str, from_address: str, eth_amount: Decimal, tx_data: str, block_num: int
    ) -> bool:
        """process_deposit with retry-queue fallback; False when the deposit
        is not safely queued — the caller holds the block cursor."""
        try:
            self.process_deposit(tx_hash, from_address, eth_amount, tx_data)
            return True
        except Exception:
            logger.exception("Unexpected error processing deposit %s, marking for retry", tx_hash)
            marked = False
            try:
                # #5009: the error can fire before create_deposit, so the
                # mark's CAS lands on zero rows. That is the same loss as a
                # raising mark — the deposit has no row and was not queued —
                # and gets the same answer: hold the cursor and alert.
                marked = self._mark_for_retry(tx_hash, "Unexpected error during processing")
            except Exception:
                logger.exception("Failed to mark deposit %s for retry", tx_hash)
            if not marked:
                # #1706: throttled per deposit — the cursor
                # stays held and this re-fires every poll
                # until the row lands or is resolved.
                self._float_alert(
                    f"block_cursor:{tx_hash}",
                    f"ALERT: block {block_num} deposit {tx_hash} could not be processed "
                    "or queued — block cursor held so the next poll retries it",
                )
                return False
            return True

    def _publish_payout_account_state(self) -> None:
        """Publish the payout account into the shared ledger state — as the
        legacy ``payout_account`` key (the wallet side's #2831 nonce-sharing
        signal) and as one entry in ``payout_account_history`` (#5156).

        The history is append-only and case-normalized: on failover to a
        host with its own payout account, the restored older ledger still
        carries the previous account in the legacy key — the only evidence
        the backup holds. The publish reads it BEFORE overwriting, so the
        dedup scan can union every account that has ever paid and a payout
        sealed by the previous account after the backup is found instead of
        paid again. Ordering is crash-safe: the history write lands before
        the legacy key is overwritten.
        """
        import json

        configured = self.genesis_wallet_address.lower()
        legacy = (get_monitor_state("payout_account") or "").strip().lower()
        raw_history = get_monitor_state("payout_account_history")
        # #5238: a damaged history is evidence, not a formatting problem.
        # Rebuilding it here shortens the list to the legacy key and the
        # configured account — every older account silently dropped — and
        # the scan's own fail-closed never engages because the list it
        # reads is valid again; a payout sealed from a forgotten account
        # becomes payable a second time. Keep the exact bytes for the
        # operator, raise the alarm, and leave the history unwritten: the
        # scan reads the damage itself and stays stopped. The legacy key
        # publish below is the orthogonal #2831 nonce-sharing signal and
        # still runs — only the damaged history is left alone. An ABSENT
        # key is a fresh ledger, not damage — the bootstrap proceeds.
        if raw_history is not None and raw_history.strip():
            try:
                parsed = json.loads(raw_history)
                damaged = not isinstance(parsed, list)
            except (TypeError, ValueError):
                damaged = True
            if damaged:
                self._float_alert(
                    "payout_account_history_corrupt",
                    "ALERT: payout_account_history is damaged — the dedup scan stays stopped "
                    "(it cannot prove what the unreadable entries hide) until an operator repairs "
                    "the ledger entry by hand. The damaged bytes are preserved as the evidence.",
                )
                logger.warning("payout_account_history damaged — preserved unwritten; scan stays stopped until repaired")
                set_monitor_state("payout_account", configured)
                return
        try:
            history = json.loads(raw_history) if raw_history else []
            if not isinstance(history, list):
                history = []
        except (TypeError, ValueError):
            history = []
        history = [str(a).strip().lower() for a in history if isinstance(a, str) and a.strip()]
        changed = False
        if legacy and legacy not in history and legacy != configured:
            history.insert(0, legacy)
            changed = True
        if configured not in history:
            history.append(configured)
            changed = True
        if changed:
            set_monitor_state("payout_account_history", json.dumps(history))
        set_monitor_state("payout_account", configured)

    def _dedup_scan_accounts(self) -> list[str] | None:
        """Every account the chain-evidence scan must cover — or None when
        the ledger state cannot be read.

        The union is the configured payout account, the append-only
        history, and the legacy key (crash-window belt and braces),
        lowercase-deduped. None means evidence may exist that cannot be
        read: falling back to the configured account there is exactly the
        single-account blindness this scan exists to close, so callers
        fail closed instead. A FRESH ledger — keys simply absent — is not
        a failure: ``get_monitor_state`` returns None-per-key without
        error and the configured account is correctly the whole union.
        """
        import json
        import sqlite3

        try:
            raw_history = get_monitor_state("payout_account_history")
            legacy = get_monitor_state("payout_account")
        except sqlite3.Error as e:
            logger.warning("payout-account scan discovery unreadable: %s — failing closed", e)
            return None
        try:
            parsed = json.loads(raw_history) if raw_history else []
        except (TypeError, ValueError) as e:
            logger.warning("payout_account_history unparseable: %s — failing closed", e)
            return None
        if raw_history and not isinstance(parsed, list):
            # #5238: parseable-but-not-a-list is damage exactly as unreadable
            # bytes are — the entries it hides cannot be enumerated.
            logger.warning("payout_account_history is not a list — failing closed")
            return None
        accounts: list[str] = []

        def _add(addr: object) -> None:
            a = str(addr or "").strip().lower()
            if a and a not in accounts:
                accounts.append(a)

        if isinstance(parsed, list):
            for entry in parsed:
                _add(entry)
        _add(legacy)
        _add(self.genesis_wallet_address)
        return accounts

    async def run(self) -> None:
        """Main polling loop.

        Sleeps in 1s ticks so a kick is noticed within ~1-2s. A fresh kick
        mtime starts a burst (polls every burst_interval for burst_window);
        between bursts the loop keeps the slow poll_interval as safety net.
        """
        # Publish the payout account in the shared ledger state so the
        # wallet-side auto-mint can detect a shared nonce space and refuse
        # to race this service's envelopes (#2831). The publish lives in
        # the running service, NOT the constructor (#5030): admin commands
        # build a BridgeMonitor from the shell's environment, and a shell
        # env that differs from the service's would overwrite what the
        # service published — re-enabling the very nonce-space sharing the
        # wallet side refuses. Refreshed every service start — a payout-
        # account rotation propagates without a wallet restart.
        try:
            self._publish_payout_account_state()
        # state publish is advisory; never block the loop
        except Exception as e:  # noqa: BLE001
            logger.warning("payout_account state publish failed: %s", e)
        logger.info("Starting bridge monitor polling loop")
        next_poll = 0.0
        while True:
            now = time.monotonic()
            kick = self._kick_mtime()
            if kick is not None and kick > self._last_kick_seen:
                self._last_kick_seen = kick
                self._burst_until = now + self.burst_window
                next_poll = 0.0
                logger.info("Poll kick received - burst polling for %ss", self.burst_window)
            if now >= next_poll:
                started = time.monotonic()
                try:
                    self.poll_ethereum()
                    self.process_retry_queue()
                    self.process_submitted_deposits()
                    self._fail_orphaned_manual_payouts()
                    self._check_queue_health()
                    self._check_stranded_deposits()
                    reclassified = reclassify_outbound_releases()
                    if reclassified:
                        logger.info("Reclassified %s outbound release(s)", reclassified)
                # monitor service-loop containment
                except Exception as e:  # noqa: BLE001
                    logger.error("Error in polling loop: %s", e)
                elapsed = time.monotonic() - started
                interval = self.burst_interval if now < self._burst_until else self.poll_interval
                # Heartbeat: an idle cycle used to log nothing at INFO, so a
                # frozen/hung cycle was indistinguishable from "nothing to
                # scan" — the exact shape of the missed-deposit outage.
                logger.info("poll cycle done in %.1fs — next poll in %ss", elapsed, interval)
                if elapsed > self.cycle_timeout:
                    logger.critical(
                        "ALERT: poll cycle ran %.0fs (limit %.0fs) — deposits went unscanned for that span",
                        elapsed,
                        self.cycle_timeout,
                    )
                next_poll = time.monotonic() + interval
            await asyncio.sleep(1.0)

    # ---- #5091: chain-evidence dedup (restore double-pay protection) ----

    @staticmethod
    def _chain_row_deposit_ref(row: dict) -> str | None:
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return None
        ref = payload.get("deposit")
        return ref if isinstance(ref, str) and ref else None

    def _classify_ref_match(self, row: dict, tx_hash: str, ait_recipient: str) -> str | None:
        """One scan row against this deposit: ``paid`` / ``anomaly`` /
        ``in_flight`` — or None when the row is not a match or is a
        sealed-failure (a reverted payout moved no value; it is correctly
        invisible here). Extracted for the complexity ratchet.
        """
        if self._chain_row_deposit_ref(row) != tx_hash:
            return None
        if row.get("block_height") is None:
            # #5157: a height-less row with status ``rejected`` is the
            # proposer's terminal refusal record — no value moved, the
            # nonce is unconsumed, and a content-identical resubmission
            # that later seals flips the same row back to confirmed, which
            # the next scan pass then reads correctly. Treating it as
            # money in motion held deposits forever: on hub, where mempool
            # transactions produce no rows at all, every height-less row
            # IS a rejected one. Any other height-less status stays
            # in_flight — the conservative reading.
            if str(row.get("status") or "").lower() == "rejected":
                return None
            return "in_flight"
        if str(row.get("status") or "").lower() not in ("confirmed", "success"):
            return None
        recipient = str(row.get("recipient") or "").lower()
        return "paid" if recipient == str(ait_recipient or "").lower() else "anomaly"

    def _deposit_chain_verdict(self, tx_hash: str, ait_recipient: str) -> tuple[str, dict | None]:
        """What the payout accounts' combined chain history says about this deposit.

        The scan is complete-history or nothing — ``_payout_account_txs``
        returns None on failure/incompleteness and this probe fails closed
        (``inconclusive``). A sealed-success transfer carrying the deposit
        reference is irrefutable proof of payment (the reference is signed
        into the envelope): ``paid`` when the recipient matches the row —
        the money reached the depositor — ``anomaly`` when it went anywhere
        else, which honest operation cannot produce. ``in_flight`` for an
        unsealed match (money possibly in motion — parallel construction is
        exactly how double-pays happen). Sealed-failed matches moved no
        value and are correctly ignored. Legacy payouts carry no reference
        at all, so nothing here can false-positive on them — and no
        recipient+amount heuristic substitutes for the missing proof.
        Priority when several rows match: paid > anomaly > in_flight —
        sealed evidence outweighs unsealed.
        """
        # #5156: the scan unions every account that has ever paid — the
        # configured account's history alone is blind to payouts a previous
        # account sealed after a ledger backup, which is exactly the
        # failover double-pay. Every account's scan is complete-or-nothing:
        # one failure anywhere means one slice of the union is unread, and
        # the unread slice may hold the proof — fail closed.
        scan_accounts = self._dedup_scan_accounts()
        if scan_accounts is None:
            return "inconclusive", None
        best: dict[str, dict] = {}
        for account in scan_accounts:
            rows = self._payout_account_txs(sender=account)
            if rows is None:
                return "inconclusive", None
            for row in rows:
                cls = self._classify_ref_match(row, tx_hash, ait_recipient)
                if cls is not None and cls not in best:
                    best[cls] = row
        for verdict in ("paid", "anomaly", "in_flight"):
            if verdict in best:
                return verdict, best[verdict]
        return "unpaid", None

    def _adopt_chain_payout(self, tx_hash: str, chain_row: dict) -> None:
        """Record the chain truth: this deposit was already paid — by a
        ledger generation a restore erased. COMPLETED with the chain hash
        as evidence; never a second payout. The critical alert is the
        restore detector: adoption should never happen in normal operation.
        """
        chain_hash = str(chain_row.get("tx_hash") or "")
        evidence = (
            f"adopted: payout for this deposit already sealed on chain as {chain_hash} "
            "(ledger-restore indicator — investigate before resuming normal operation)"
        )
        adopted = update_deposit(
            tx_hash,
            status=BridgeDepositStatus.COMPLETED,
            ait_tx_hash=chain_hash,
            error_message=evidence,
            expected_statuses={BridgeDepositStatus.PENDING, BridgeDepositStatus.PENDING_RETRY},
        )
        if adopted:
            logger.critical(
                "ALERT: deposit %s was already paid on chain (%s) — adopted instead of re-paying. "
                "This means the ledger was restored from an older backup; reconcile before resuming (#5096/#5097)",
                tx_hash,
                chain_hash,
            )
        else:
            logger.warning("Deposit %s chain adoption lost CAS — row moved on; no payout posted", tx_hash)

    def _note_inflight_wait(self, tx_hash: str) -> None:
        """Track the onset of an in-flight deferral and raise a critical
        alert once it outlives the horizon (#5157). On hub, mempool
        transactions produce no scan rows at all, so a persistent
        in-flight verdict is never ordinary mempool waiting — it means the
        chain semantics produced something the scan cannot adjudicate, and
        the deposit would otherwise wait silently forever. In-memory by
        design: a restart re-ages the horizon, which is acceptable for an
        operator signal and keeps the alert out of the money path's
        schema. Fires once per onset; resolution clears the clock."""
        now = time.monotonic()
        onset = self._inflight_first_seen.setdefault(tx_hash, now)
        if tx_hash in self._inflight_alerted:
            return
        if now - onset >= self.inflight_alert_seconds:
            self._inflight_alerted.add(tx_hash)
            logger.critical(
                "ALERT: deposit %s held %.0fs by an unsealed chain row carrying its reference — "
                "a real in-flight wait should resolve in mempool time; investigate before writing off",
                tx_hash,
                now - onset,
            )

    def _clear_inflight_wait(self, tx_hash: str) -> None:
        """The wait resolved (any verdict other than in_flight) — reset the
        clock so a later independent wait starts a fresh horizon."""
        self._inflight_first_seen.pop(tx_hash, None)
        self._inflight_alerted.discard(tx_hash)

    def _chain_dedup_intercept(self, tx_hash: str, ait_recipient: str, **priced_fields: str) -> bool:
        """True when construction must NOT proceed: the deposit is already
        paid on chain (adopted), the evidence is anomalous or in motion
        (deferred), or the scan could not prove cleanliness (fail closed).
        Priced fields (ait_amount, price snapshots) ride the deferral so the
        retry path never recomputes — the first computed amount stays THE
        amount, exactly like the slot deferral's field carry.
        """
        verdict, chain_row = self._deposit_chain_verdict(tx_hash, ait_recipient)
        if verdict != "in_flight":
            self._clear_inflight_wait(tx_hash)
        if verdict == "unpaid":
            return False
        if verdict == "paid" and chain_row is not None:
            self._adopt_chain_payout(tx_hash, chain_row)
            return True
        if verdict == "anomaly" and chain_row is not None:
            marker = "chain-evidence anomaly"
            row = get_deposit(tx_hash)
            held = marker in ((row or {}).get("error_message") or "")
            self._defer_for_slot(
                tx_hash,
                reason=(
                    f"{marker}: payout carrying this deposit's reference sealed on chain "
                    f"to a different recipient ({chain_row.get('tx_hash')}) — held for operator review"
                ),
                **priced_fields,
            )
            if not held:
                logger.critical(
                    "ALERT: deposit %s payout reference sealed on chain to a DIFFERENT recipient (%s) — "
                    "held for review; honest operation cannot produce this",
                    tx_hash,
                    chain_row.get("tx_hash"),
                )
            return True
        if verdict == "in_flight":
            self._note_inflight_wait(tx_hash)
            self._defer_for_slot(
                tx_hash,
                reason="a payout carrying this deposit's reference is unsealed on chain — awaiting its verdict",
                **priced_fields,
            )
            return True
        # inconclusive — the scan could not prove the deposit unpaid; fail closed
        self._defer_for_slot(
            tx_hash,
            reason="chain dedup scan inconclusive — failing closed rather than risking a re-pay",
            **priced_fields,
        )
        return True

    def _submit_retry_payout(self, d: dict, tx_hash: str, ait_recipient: str, ait_amount) -> None:
        """Build, CAS-record, and post one retry payout. Runs under the admin
        lock; every failure path re-queues or keeps SUBMITTED for the sweep —
        nothing here broadcasts twice. (Moved to runtime.py for #5091 — the
        chain-dedup intercept lives beside it; main.py sat at the module-size
        ceiling.)"""
        if self._payout_in_flight():
            self._defer_for_slot(tx_hash)
            return
        if self._chain_dedup_intercept(tx_hash, ait_recipient, ait_amount=str(ait_amount)):
            return
        logger.info("Retrying deposit %s: %s AIT to %s", tx_hash, ait_amount, ait_recipient)
        try:
            transaction = self._build_signed_transfer(ait_recipient, ait_amount, deposit_ref=tx_hash)
            payout_hash = self._envelope_tx_hash(transaction) if transaction else None
        except Exception:
            # One bad row must not kill the queue — re-queue it and
            # continue with the rest. Nothing was broadcast, so a fresh
            # attempt next pass is safe.
            logger.exception("Retry %s: payout build failed unexpectedly", tx_hash)
            transaction, payout_hash = None, None
        if not transaction or not payout_hash:
            self._resolve_build_failure(tx_hash, "Retry: failed to build signed payout")
            return
        if not update_deposit(
            tx_hash,
            signed_tx=json.dumps(transaction),
            envelope_hash=payout_hash,
            submitted_height=self._head_height(),
            rebroadcast_count=0,
            ait_tx_hash=payout_hash,
            status=BridgeDepositStatus.SUBMITTED,
            retry_count=d.get("retry_count", 0),
            expected_statuses={BridgeDepositStatus.PENDING_RETRY},
        ):
            # Lost the CAS — the row moved on (write-off, wallet-side
            # completion, …). Posting now would pay a row another
            # writer already settled or killed.
            logger.warning("Retry deposit %s SUBMITTED write lost CAS — row moved on; not posting", tx_hash)
            return
        posted = self._post_signed_tx(transaction)
        # Same fix-up as _submit_payout: the seal probe keys on
        # ait_tx_hash, so it must hold the hash the chain reported.
        self._adopt_posted_hash(tx_hash, posted, payout_hash)
        if posted:
            logger.info("Retry payout for deposit %s broadcast as %s", tx_hash, posted)
        else:
            # Stay SUBMITTED — the sweep rebroadcasts the same envelope.
            update_deposit(
                tx_hash,
                error_message="Retry submit failed — awaiting rebroadcast",
                expected_statuses={BridgeDepositStatus.SUBMITTED},
            )
            if self._post_rejection_is_nonce_conflict():
                self._float_alert(
                    f"retry_nonce:{tx_hash}",
                    f"ALERT: retry payout {payout_hash} for deposit {tx_hash} rejected — "
                    f"nonce slot occupied ({(self._last_post_rejection or '')[:160]}). "
                    "The sweep's auto-abandon proof owns recovery",
                )
