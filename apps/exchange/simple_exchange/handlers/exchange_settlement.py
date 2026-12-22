"""Settlement-side exchange handlers — signed order cancel and the internal
settlement event intake (prepaid credit, order funded/backing expiry,
debit refund, trade state).

Split out of ``exchange.py`` verbatim; ``ExchangeMixin`` in the facade
inherits this mixin so every method stays reachable (and patchable) as
``ExchangeMixin.<name>``.
"""

import re
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from aitbc.aitbc_logging import get_logger
from aitbc.operations import BeginStatus, request_hash
from aitbc.utils.decimal import to_decimal as _to_decimal

from ..db import _SETTLEMENT_STATES, connect_db, to_ticks
from .base import _env_int, _idempotency_key, _rate_limit_hit, get_operation_ledger
from .exchange_helpers import (
    _CANCEL_ENVELOPE_FIELDS,
    _TRADE_STATE_FORWARD,
    _apply_exchange_fee,
    _cancel_settlement_effects,
    _close_buy_debit,
    _prepaid_spendable,
    _settlement_enabled,
    _signed_orders_required,
    get_db_path,
)

logger = get_logger(__name__)


def _event_head_height(head, probe) -> int | None:
    """Trustworthy chain head for a settlement event (#3047).

    The wallet monitor polls the chain every cycle and stamps its fresh
    height on funding/credit events; an absent or malformed stamp falls
    back to ``probe`` — the node's live ``/rpc/head`` lookup. ``None``
    means no trustworthy head exists — settlement callers must fail
    closed: the matching pass cannot run its lazy expiry sweep or expiry
    predicate without one, and the documented #1554 fail-open residual
    belongs to the unsigned path only, never to funded settlement.

    Module-level (not a mixin method) so spec'd handler mocks in tests
    cannot silently stub it out.
    """
    if isinstance(head, int) and not isinstance(head, bool):
        return head
    return probe()


# Chain transaction hashes are 0x + 64 hex. The internal endpoint stores and
# dedupes them — an unvalidated spelling made the UNIQUE constraint
# case/prefix-sensitive, so "0xAB…" and "0xab…" were two different deposits
# (#3048). Normalize to the lowercase form before it touches the ledger.
_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _chain_tx_hash(value) -> str | None:
    """Canonical lowercase ``0x`` + 64-hex form of a chain tx hash, or
    ``None`` when the value is not hash-shaped."""
    s = str(value or "").strip()
    return s.lower() if _TX_HASH_RE.fullmatch(s) else None


def _order_funded_apply(cursor, *, order_id, locked, backing, head_height, match_orders):
    """``order_funded`` transaction body — extracted for the C901 ratchet.

    ``match_orders`` is the handler's bound ``_match_orders_in_txn``; the
    funding flip and the re-match commit in the same transaction."""
    row = cursor.execute(
        "SELECT order_type, status, funded_state, price, remaining, filled, user_address, expiry_height, backing_tx_hash "
        "FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if row is None:
        return 404, {"error": "Order not found"}
    if row[1] != "open" or row[2] != "unfunded":
        # #3231: 200-unchanged is only a true idempotent retry — the stored
        # backing hash must equal the posted one. A cancel, expiry flip or
        # a different lock's funding must read as 409 so the settlement
        # monitor takes its lock-refund path instead of marking the order
        # "funded" and stranding the escrow.
        if row[8] is not None and row[8] == backing:
            return {"ok": True, "order_id": order_id, "funded_state": row[2], "unchanged": True}
        return 409, {"error": f"Order not fundable ({row[1]}/{row[2]})"}
    if row[0] != "SELL":
        return 400, {"error": "order_funded applies to SELL orders (escrow lock)"}
    # #3047: the backing window bounds funding too — a lock landing
    # after expiry_height must not fund the order; the 409 sends the
    # monitor down its lock-refund path instead.
    if row[7] is not None and row[7] <= head_height:
        return 409, {"error": "Order expired"}
    remaining = _to_decimal(row[4])
    required = to_ticks(remaining + _apply_exchange_fee(remaining)[0])
    if locked < required:
        return 409, {"error": f"Lock below required cover ({locked} < {required} ticks)"}
    # #3048: one escrow lock funds exactly one order — the same
    # backing hash on a second order would count one lock as
    # cover for two releases.
    clash = cursor.execute("SELECT id FROM orders WHERE backing_tx_hash = ? AND id != ?", (backing, order_id)).fetchone()
    if clash is not None:
        return 409, {"error": "backing_tx_hash already funds another order"}
    cursor.execute(
        "UPDATE orders SET funded_state = 'funded', locked_ticks = ?, backing_tx_hash = ?, funded_at = ? WHERE id = ?",
        (locked, backing, datetime.now(UTC).isoformat(), order_id),
    )
    order = {
        "id": order_id,
        "order_type": "SELL",
        "price": row[3],
        "remaining": row[4],
        "filled": row[5],
        "status": "open",
        "funded_state": "funded",
        "user_address": row[6],
        "expiry_height": row[7],
    }
    match_orders(cursor, order, head_height=head_height, guard_address=row[6])
    return {"ok": True, "order_id": order_id, "funded_state": "funded", "order": order}


def _trade_state_apply(cursor, *, trade_id, state, data):
    """``trade_state`` transaction body — extracted for the C901 ratchet.

    Forward-only mirror of the wallet ledger's settlement state; a
    'refunded'/'failed' transition releases the trade's committed ETH
    back to the buyer's prepaid debit."""
    row = cursor.execute("SELECT settlement_state, buy_order_id, total FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if row is None:
        return 404, {"error": "Trade not found"}
    current = row[0]
    if current is None:
        return 409, {"error": "Trade is not in the settlement machine"}
    if current == state:
        return {"ok": True, "trade_id": trade_id, "settlement_state": state, "unchanged": True}
    if state not in _TRADE_STATE_FORWARD.get(current, frozenset()):
        return 409, {"error": f"settlement_state cannot move {current} -> {state}"}
    cursor.execute(
        "UPDATE trades SET settlement_state = ?, "
        "settlement_eth_tx_hash = COALESCE(?, settlement_eth_tx_hash), "
        "settlement_ait_tx_hash = COALESCE(?, settlement_ait_tx_hash), "
        "settlement_fee_tx_hash = COALESCE(?, settlement_fee_tx_hash) WHERE id = ?",
        (
            state,
            _chain_tx_hash(data.get("eth_tx_hash")),
            _chain_tx_hash(data.get("ait_tx_hash")),
            _chain_tx_hash(data.get("fee_tx_hash")),
            trade_id,
        ),
    )
    released = None
    # #3366: 'failed' (operator write-off of a pre-release row) abandons
    # the trade the same way a refund does for the buyer — the committed
    # ETH returns to spendable. The seller's AIT leg is the wallet
    # ledger's problem, not this mirror's.
    if state in ("refunded", "failed") and row[1] is not None:
        deb = cursor.execute(
            "SELECT COALESCE(committed_eth, '0') FROM prepaid_debits WHERE order_id = ?", (row[1],)
        ).fetchone()
        if deb is not None:
            new_committed = _to_decimal(deb[0]) - _to_decimal(row[2])
            if new_committed < 0:
                logger.warning("trade %s refund underflowed committed_eth — clamped", trade_id)
                new_committed = Decimal(0)
            released = str(_to_decimal(deb[0]) - new_committed)
            cursor.execute("UPDATE prepaid_debits SET committed_eth = ? WHERE order_id = ?", (str(new_committed), row[1]))
    return {"ok": True, "trade_id": trade_id, "settlement_state": state, "released_eth": released}


class ExchangeSettlementMixin:
    """Signed cancel commit and typed internal settlement events."""

    def handle_cancel_order(self, order_id_str: str) -> None:
        """POST /api/orders/<id>/cancel — signed cancel (design section 6)."""
        if not _signed_orders_required():
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        # #1678: signed cancel costs a secp256k1 verify like placement — same
        # per-IP budget, checked before the body is even read.
        max_per_min = _env_int("EXCHANGE_MAX_ORDERS_PER_MIN", 20)
        if _rate_limit_hit(f"ip:{self._client_ip()}:cancel", max_per_min):
            self.send_json_response({"error": "Order cancel rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        data = self._read_json_body()  # type: ignore[attr-defined]
        if not data:
            self.send_error(400, "Missing request body")  # type: ignore[attr-defined]
            return
        verified = self._verify_signed_body(data, _CANCEL_ENVELOPE_FIELDS)
        if verified is None:
            return
        envelope, address, _env_hash = verified
        if _rate_limit_hit(f"addr:{address}:cancel", max_per_min):
            self.send_json_response({"error": "Order cancel rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        field_error = self._cancel_envelope_error(envelope)
        if field_error is not None:
            self.send_error(400, field_error)  # type: ignore[attr-defined]
            return
        try:
            path_id = int(order_id_str)
        except ValueError:
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        if envelope["order_id"] != path_id:
            self.send_error(400, "order_id mismatch")  # type: ignore[attr-defined]
            return
        if self._live_head_if_unexpired(envelope["expiry_height"], "Cancel") is None:
            return
        self._commit_cancel(data, envelope, address, path_id)

    def _commit_cancel(self, data, envelope, address, order_id) -> None:
        conn = connect_db(get_db_path(), timeout=30)
        operation_attempt = 0
        idempotency_key = _idempotency_key(self)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            if idempotency_key:
                begin = get_operation_ledger().begin(idempotency_key, "cancel_order", request_hash(data), conn=conn)
                if begin.status is not BeginStatus.EXECUTE:
                    conn.rollback()
                    self._send_operation_result(begin)  # type: ignore[attr-defined]
                    return
                operation_attempt = begin.attempt
            row = cursor.execute("SELECT user_address, status FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                conn.rollback()
                self.send_json_response({"error": "Order not found"}, status=404)  # type: ignore[attr-defined]
                return
            owner, status = row[0], row[1]
            if not owner or owner.lower() != address.lower():
                conn.rollback()
                self.send_json_response({"error": "Not the order owner"}, status=403)  # type: ignore[attr-defined]
                return
            if status != "open":
                # Same write lock decides the race: whoever commits first wins
                # and the loser reads the committed state — deterministic 409.
                conn.rollback()
                self.send_json_response(  # type: ignore[attr-defined]
                    {"error": f"Order not cancellable ({status})"}, status=409
                )
                return
            if envelope["account_nonce"] != self._expected_nonce(cursor, address) or not self._claim_nonce(
                cursor, address, envelope["account_nonce"]
            ):
                conn.rollback()
                self.send_json_response({"error": "Stale account_nonce"}, status=409)  # type: ignore[attr-defined]
                return
            cursor.execute(
                "UPDATE orders SET status = 'cancelled', cancelled_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), order_id),
            )
            result = {"id": order_id, "status": "cancelled"}
            _cancel_settlement_effects(cursor, order_id, result)
            if idempotency_key and not get_operation_ledger().complete(idempotency_key, operation_attempt, result, conn=conn):
                raise RuntimeError("operation lease superseded mid-transaction")
            conn.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError):
            conn.rollback()
            if idempotency_key and operation_attempt:
                get_operation_ledger().fail(idempotency_key, operation_attempt, "order cancel failed")
            logger.exception("Order cancel failed")
            self.send_json_response({"error": "Order cancel failed"}, status=503)  # type: ignore[attr-defined]
            return
        finally:
            conn.close()
        self.send_json_response(result)  # type: ignore[attr-defined]

    def handle_internal_settlement(self) -> None:
        """POST /api/internal/exchange-settlement — typed settlement events."""
        if not _settlement_enabled():
            # 503, not 404: the wallet monitor maps a 404 to "order gone" and
            # refunds the lock — a flag-off exchange must read as retryable.
            self.send_json_response({"error": "exchange settlement disabled"}, status=503)  # type: ignore[attr-defined]
            return
        if not self._peer_is_loopback():
            self.send_error(403, "Forbidden")  # type: ignore[attr-defined]
            return
        headers = getattr(self, "headers", None)
        if headers is None or headers.get("X-Forwarded-For") or headers.get("X-Real-IP"):
            # A proxy hop always stamps one of these — refuse so a future
            # nginx rule can never expose this endpoint through loopback.
            self.send_error(403, "Forbidden")  # type: ignore[attr-defined]
            return
        if not self._require_internal_api_key():  # type: ignore[attr-defined]
            return
        data = self._read_json_body()  # type: ignore[attr-defined]
        if not data:
            self.send_error(400, "Missing request body")  # type: ignore[attr-defined]
            return
        dispatch = {
            "prepaid_credit": self._event_prepaid_credit,
            "order_funded": self._event_order_funded,
            "order_backing_expired": self._event_order_backing_expired,
            "order_lock_resolved": self._event_order_lock_resolved,
            "debit_refund": self._event_debit_refund,
            "trade_state": self._event_trade_state,
        }
        handler = dispatch.get(str(data.get("event")))
        if handler is None:
            self.send_error(400, "Unknown settlement event")  # type: ignore[attr-defined]
            return
        handler(data)

    def _internal_txn(self, work):
        """Open a BEGIN IMMEDIATE transaction around an event application.
        ``work(cursor)`` returns the response dict or (status, payload) on a
        refused event — refusals roll back like the request paths do."""
        conn = connect_db(get_db_path(), timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            outcome = work(cursor)
            if isinstance(outcome, tuple):
                conn.rollback()
                self.send_json_response(outcome[1], status=outcome[0])  # type: ignore[attr-defined]
                return
            conn.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError):
            conn.rollback()
            logger.exception("Internal settlement event failed")
            self.send_json_response({"error": "Settlement event failed"}, status=503)  # type: ignore[attr-defined]
            return
        finally:
            conn.close()
        self.send_json_response(outcome)  # type: ignore[attr-defined]

    def _event_prepaid_credit(self, data: dict) -> None:
        """Credit a node-tagged ETH deposit, then fund the node's still-open
        unfunded BUYs (id order) while the spendable covers them —
        re-matching each in the same transaction."""
        from aitbc.crypto.signature_recovery import canonical_address

        tx_hash = _chain_tx_hash(data.get("eth_tx_hash"))
        head = data.get("head")
        try:
            # The monitor derives this from tag text a user typed — any case.
            # Orders and the registry store the canonical EIP-55 form.
            node = canonical_address(str(data.get("node_address") or ""), strict=True)
        except ValueError:
            self.send_error(400, "prepaid_credit requires a 0x + 40-hex node_address")  # type: ignore[attr-defined]
            return
        try:
            amount = _to_decimal(data.get("amount_eth"))
        except (InvalidOperation, ValueError, TypeError):
            amount = Decimal(0)
        if tx_hash is None or amount <= 0:
            # #3048: the deposit hash is the dedupe key AND the only chain
            # evidence — an unvalidated string let "0xAB…" and "0xab…"
            # (or garbage) each mint a fresh credit row.
            self.send_error(400, "prepaid_credit requires node_address, amount_eth > 0, and a 0x + 64-hex eth_tx_hash")  # type: ignore[attr-defined]
            return

        # #3047 fail-closed: funding + matching commit prepaid backing, so
        # they need a trustworthy head for the expiry sweep/predicate. With
        # none, refuse retryably (503 — the monitor leaves the deposit
        # unmarked and reposts) instead of falling into the #1554
        # unsigned-path fail-open.
        head_height = _event_head_height(head, self._chain_head_height)
        if head_height is None:
            self.send_json_response({"error": "Chain head unavailable"}, status=503)  # type: ignore[attr-defined]
            return

        def work(cursor):
            status_row = cursor.execute("SELECT status FROM node_registry WHERE address = ?", (node,)).fetchone()
            if status_row is None or status_row[0] != "registered":
                # Unattributable deposit — the monitor records it for operator
                # handling; crediting it would strand ETH no order can draw on.
                return 409, {"error": "node_address is not a registered exchange node"}
            cursor.execute(
                "INSERT OR IGNORE INTO prepaid_deposits (node_address, amount_eth, eth_tx_hash) VALUES (?, ?, ?)",
                (node, str(amount), tx_hash),
            )
            credited = cursor.rowcount > 0
            funded: list[int] = []
            # #3047: expire before funding — an order whose backing window
            # already closed must not be debited and matched; the lazy
            # sweep flips it to expired/backing_expired and releases any
            # open debit inside this same transaction.
            self._expire_open_orders(cursor, head_height)
            for oid, total, expiry_height in cursor.execute(
                "SELECT id, total, expiry_height FROM orders WHERE user_address = ? AND order_type = 'BUY' "
                "AND status = 'open' AND funded_state = 'unfunded' ORDER BY id",
                (node,),
            ).fetchall():
                cost = _to_decimal(total)
                if _prepaid_spendable(cursor, node) < cost:
                    continue
                cursor.execute(
                    "INSERT INTO prepaid_debits (node_address, order_id, amount_eth, state) VALUES (?, ?, ?, 'open')",
                    (node, oid, str(cost)),
                )
                cursor.execute(
                    "UPDATE orders SET funded_state = 'funded', funded_at = ? WHERE id = ?",
                    (datetime.now(UTC).isoformat(), oid),
                )
                row = cursor.execute("SELECT price, remaining, filled FROM orders WHERE id = ?", (oid,)).fetchone()
                order = {
                    "id": oid,
                    "order_type": "BUY",
                    "price": row[0],
                    "remaining": row[1],
                    "filled": row[2],
                    "status": "open",
                    "funded_state": "funded",
                    "user_address": node,
                    "expiry_height": expiry_height,
                }
                self._match_orders_in_txn(cursor, order, head_height=head_height, guard_address=node)
                funded.append(oid)
            return {"ok": True, "credited": credited, "funded_orders": funded}

        self._internal_txn(work)

    def _event_order_funded(self, data: dict) -> None:
        """A SELL's escrow lock landed: flip it to 'funded' when the recorded
        lock covers remaining + fee, then re-run matching inside the same
        transaction."""
        order_id = data.get("order_id")
        locked = data.get("locked_ticks")
        # #3048: the backing hash is the escrow evidence — empty or
        # misshapen meant a "funded" SELL gated its ETH release on
        # nothing (the driver skips the canonical recheck on a missing
        # hash). Require a real hash and store it normalized.
        backing = _chain_tx_hash(data.get("backing_tx_hash"))
        head = data.get("head")
        if (
            not isinstance(order_id, int)
            or isinstance(order_id, bool)
            or not isinstance(locked, int)
            or isinstance(locked, bool)
        ):
            self.send_error(400, "order_funded requires integer order_id and locked_ticks")  # type: ignore[attr-defined]
            return
        if backing is None:
            self.send_error(400, "order_funded requires a 0x + 64-hex backing_tx_hash")  # type: ignore[attr-defined]
            return

        # #3047 fail-closed — same rule as prepaid_credit: the re-match
        # commits escrow-backed fills, so it needs a trustworthy head.
        head_height = _event_head_height(head, self._chain_head_height)
        if head_height is None:
            self.send_json_response({"error": "Chain head unavailable"}, status=503)  # type: ignore[attr-defined]
            return

        def work(cursor):
            return _order_funded_apply(
                cursor,
                order_id=order_id,
                locked=locked,
                backing=backing,
                head_height=head_height,
                match_orders=self._match_orders_in_txn,
            )

        self._internal_txn(work)

    def _event_order_lock_resolved(self, data: dict) -> None:
        """The wallet scan's write-back (#5015): this order's lock is fully
        accounted for — the remainder was refunded, left as dust, or never
        existed — so the retention purge may delete the row.

        Idempotent first-wins: a repost after a crash is a 200 no-op, and
        the first resolution timestamp stands. Without the write-back the
        purge cannot distinguish an accounted lock from one the scan still
        owes, so unwritten orders are retained — the safe direction."""
        order_id = data.get("order_id")
        if not isinstance(order_id, int) or isinstance(order_id, bool):
            self.send_error(400, "order_lock_resolved requires integer order_id")  # type: ignore[attr-defined]
            return

        def work(cursor):
            row = cursor.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                return 404, {"error": "Order not found"}
            cursor.execute(
                "UPDATE orders SET lock_resolved_at = CURRENT_TIMESTAMP WHERE id = ? AND lock_resolved_at IS NULL",
                (order_id,),
            )
            return {"ok": True, "order_id": order_id, "lock_resolved": True}

        self._internal_txn(work)

    def _event_order_backing_expired(self, data: dict) -> None:
        """The monitor can no longer prove an order's backing — mark it and
        release any open prepaid debit (same txn).

        #3048: this used to flip ANY order unconditionally. It now needs
        the caller-supplied head at/past the order's own expiry_height —
        the monitor already filters on exactly that, so a buggy or hostile
        caller can no longer expire orders whose window is still open."""
        order_id = data.get("order_id")
        head = data.get("head")
        if not isinstance(order_id, int) or isinstance(order_id, bool) or not isinstance(head, int) or isinstance(head, bool):
            self.send_error(400, "order_backing_expired requires integer order_id and head")  # type: ignore[attr-defined]
            return

        def work(cursor):
            row = cursor.execute("SELECT status, expiry_height FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                return 404, {"error": "Order not found"}
            if row[0] != "open":
                return 409, {"error": f"Order not open ({row[0]})"}
            if row[1] is None or head < int(row[1]):
                return 409, {"error": "Supplied head is not at/past the order's expiry_height"}
            cursor.execute("UPDATE orders SET funded_state = 'backing_expired' WHERE id = ?", (order_id,))
            _close_buy_debit(cursor, order_id)
            return {"ok": True, "order_id": order_id, "funded_state": "backing_expired"}

        self._internal_txn(work)

    def _event_debit_refund(self, data: dict) -> None:
        """Close a buy order's open debit — the uncommitted residual returns
        to spendable. Idempotent: a closed debit is a no-op."""
        order_id = data.get("order_id")
        if not isinstance(order_id, int) or isinstance(order_id, bool):
            self.send_error(400, "debit_refund requires integer order_id")  # type: ignore[attr-defined]
            return

        def work(cursor):
            # #3048: releasing the reservation while the order is still
            # open lets the same prepaid balance be re-reserved elsewhere —
            # and a later match blindly increments committed_eth on the
            # closed debit, so obligations can exceed deposits.
            order = cursor.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
            if order is None:
                return 404, {"error": "Order not found"}
            if order[0] == "open":
                return 409, {"error": "Cannot refund the debit of an open order"}
            deb = cursor.execute(
                "SELECT amount_eth, COALESCE(committed_eth, '0'), state FROM prepaid_debits WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if deb is None:
                return 404, {"error": "No prepaid debit for order"}
            refunded = str(_to_decimal(deb[0]) - _to_decimal(deb[1])) if deb[2] == "open" else None
            _close_buy_debit(cursor, order_id)
            return {"ok": True, "order_id": order_id, "refunded_eth": refunded, "was": deb[2]}

        self._internal_txn(work)

    def _event_trade_state(self, data: dict) -> None:
        """Mirror the wallet ledger's settlement state onto the tape row —
        forward-only; a 'refunded' trade releases its committed ETH back to
        the buyer's prepaid balance (a 'settled' trade deliberately does NOT:
        committed is cumulative, the ETH is gone)."""
        trade_id = data.get("trade_id")
        state = str(data.get("state") or "")
        if not isinstance(trade_id, int) or isinstance(trade_id, bool) or state not in _SETTLEMENT_STATES:
            self.send_error(400, "trade_state requires integer trade_id and a valid state")  # type: ignore[attr-defined]
            return
        # #3048: 'refunded' recredits committed ETH to the buyer's prepaid
        # balance — the one transition that moves money backwards. It must
        # carry the refund leg's chain hash as evidence, not just a state
        # label from the shared credential.
        if state == "refunded" and _chain_tx_hash(data.get("ait_tx_hash")) is None:
            self.send_error(400, "trade_state 'refunded' requires a 0x + 64-hex ait_tx_hash")  # type: ignore[attr-defined]
            return

        def work(cursor):
            return _trade_state_apply(cursor, trade_id=trade_id, state=state, data=data)

        self._internal_txn(work)
