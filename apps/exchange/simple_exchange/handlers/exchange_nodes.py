"""Node-registry exchange handlers — signed node register/payout claims,
the participants board, and the settlement watchlist.

Split out of ``exchange.py`` verbatim; ``ExchangeMixin`` in the facade
inherits this mixin so every method stays reachable (and patchable) as
``ExchangeMixin.<name>``.
"""

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal

from aitbc.aitbc_logging import get_logger

from ..db import connect_db
from .base import (
    _RATE_BUCKETS,  # noqa: F401 - tests clear rate buckets via __globals__
    _RATE_LOCK,  # noqa: F401 - tests clear rate buckets via __globals__
    _env_int,
    _rate_limit_hit,
)
from .exchange_helpers import (
    _MAX_REGISTRY_ROWS,
    _PAYOUT_ACTION,
    _PAYOUT_ENVELOPE_FIELDS,
    _REGISTER_ACTION,
    _REGISTER_ENVELOPE_FIELDS,
    _WATCHLIST_LOGGED,
    _env_decimal,
    _is_int64,
    _note_watchlist_logged,
    _payout_address_blocked,
    _settlement_enabled,
    _signed_orders_required,
    get_db_path,
)

logger = get_logger(__name__)


def _register_envelope_error(envelope: dict, address: str) -> str | None:
    """Static field checks on a verified register envelope; None = clean."""
    if envelope["action"] != _REGISTER_ACTION:
        return "Invalid register action"
    if envelope["address"] != address:
        return "Envelope address mismatch"
    if not isinstance(envelope["label"], str) or not envelope["label"].strip():
        return "Invalid label"
    if not _is_int64(envelope["account_nonce"]):
        return "Invalid account_nonce"
    if not _is_int64(envelope["expiry_height"]):
        return "Invalid expiry_height"
    return None


def _payout_envelope_error(envelope: dict) -> tuple[str | None, str | None]:
    """(error, eth_address) for a verified set-payout envelope.

    error set ⇒ reject with 400; otherwise eth_address is the validated
    EIP-55 claim the commit path consumes.
    """
    if envelope["action"] != _PAYOUT_ACTION:
        return "Invalid set_payout action", None
    from eth_utils import is_checksum_address

    eth_address = envelope["eth_address"]
    if not isinstance(eth_address, str) or not is_checksum_address(eth_address):
        return "Invalid eth_address (EIP-55 checksum form required)", None
    if _payout_address_blocked(eth_address):
        return "Invalid eth_address (reserved address)", None
    if not _is_int64(envelope["account_nonce"]):
        return "Invalid account_nonce", None
    if not _is_int64(envelope["expiry_height"]):
        return "Invalid expiry_height", None
    return None, eth_address


class ExchangeNodesMixin:
    """Node registration, payout claims, participants board, watchlist."""

    def handle_node_register(self) -> None:
        """POST /api/exchange/nodes — claim a seeded registry row by signature."""
        if not _signed_orders_required():
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        if _rate_limit_hit(f"ip:{self._client_ip()}:reg", _env_int("EXCHANGE_REGISTER_PER_MIN", 5)):
            self.send_json_response({"error": "Rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        data = self._read_json_body()  # type: ignore[attr-defined]
        if not data:
            self.send_error(400, "Missing request body")  # type: ignore[attr-defined]
            return
        verified = self._verify_signed_body(data, _REGISTER_ENVELOPE_FIELDS)
        if verified is None:
            return
        envelope, address, env_hash = verified
        err = _register_envelope_error(envelope, address)
        if err is not None:
            self.send_error(400, err)  # type: ignore[attr-defined]
            return
        # #2843: a leaked signed claim must not stay valid until its nonce is
        # consumed — bound it by chain height like order/cancel envelopes.
        if self._live_head_if_unexpired(envelope["expiry_height"], "Register") is None:
            return
        self._commit_register(envelope, address, env_hash)

    def _commit_register(self, envelope, address, env_hash) -> None:
        conn = connect_db(get_db_path(), timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            row = cursor.execute("SELECT label, status FROM node_registry WHERE address = ?", (address,)).fetchone()
            if row is None:
                conn.rollback()
                self.send_json_response({"error": "Address not in registry seed"}, status=403)  # type: ignore[attr-defined]
                return
            if row[1] != "seeded":
                conn.rollback()
                self.send_json_response({"error": "Node already registered"}, status=409)  # type: ignore[attr-defined]
                return
            if envelope["label"].strip() != row[0]:
                conn.rollback()
                self.send_json_response({"error": "Label is pinned by the registry seed"}, status=400)  # type: ignore[attr-defined]
                return
            if envelope["account_nonce"] != self._expected_nonce(cursor, address) or not self._claim_nonce(
                cursor, address, envelope["account_nonce"]
            ):
                conn.rollback()
                self.send_json_response({"error": "Stale account_nonce"}, status=409)  # type: ignore[attr-defined]
                return
            cursor.execute(
                "UPDATE node_registry SET status = 'registered', registered_tx = ?, registered_at = ? WHERE address = ?",
                (env_hash, datetime.now(UTC).isoformat(), address),
            )
            result = {
                "address": address,
                "label": row[0],
                "status": "registered",
                "next_nonce": envelope["account_nonce"] + 1,
            }
            conn.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError):
            conn.rollback()
            logger.exception("Node registration failed")
            self.send_json_response({"error": "Registration failed"}, status=503)  # type: ignore[attr-defined]
            return
        finally:
            conn.close()
        self.send_json_response(result)  # type: ignore[attr-defined]

    def handle_set_payout(self) -> None:
        """POST /api/exchange/nodes/payout — signed exchange_set_payout claim.

        ETH-8 phase 3 (dark): only exists under EXCHANGE_SETTLEMENT_ENABLED;
        flag-off answers 404 exactly like an unregistered route. The claimed
        address must be EIP-55 checksum form — a typo'd or lowercase address
        can never be accepted into the payout path.
        """
        if not _settlement_enabled():
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        if _rate_limit_hit(f"ip:{self._client_ip()}:payout", _env_int("EXCHANGE_REGISTER_PER_MIN", 5)):
            self.send_json_response({"error": "Rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        data = self._read_json_body()  # type: ignore[attr-defined]
        if not data:
            self.send_error(400, "Missing request body")  # type: ignore[attr-defined]
            return
        verified = self._verify_signed_body(data, _PAYOUT_ENVELOPE_FIELDS)
        if verified is None:
            return
        envelope, address, env_hash = verified
        err, eth_address = _payout_envelope_error(envelope)
        if err is not None:
            self.send_error(400, err)  # type: ignore[attr-defined]
            return
        # #2843: same time bound as register — see handle_node_register.
        if self._live_head_if_unexpired(envelope["expiry_height"], "Payout") is None:
            return
        self._commit_payout(envelope, address, env_hash, eth_address)

    def _commit_payout(self, envelope, address, env_hash, eth_address) -> None:
        conn = connect_db(get_db_path(), timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            row = cursor.execute("SELECT status, eth_address FROM node_registry WHERE address = ?", (address,)).fetchone()
            if row is None or row[0] != "registered":
                conn.rollback()
                self.send_json_response({"error": "Node not registered"}, status=403)  # type: ignore[attr-defined]
                return
            old_eth = row[1]
            if envelope["account_nonce"] != self._expected_nonce(cursor, address) or not self._claim_nonce(
                cursor, address, envelope["account_nonce"]
            ):
                conn.rollback()
                self.send_json_response({"error": "Stale account_nonce"}, status=409)  # type: ignore[attr-defined]
                return
            now = datetime.now(UTC).isoformat()
            cursor.execute(
                "UPDATE node_registry SET eth_address = ?, eth_address_set_at = ? WHERE address = ?",
                (eth_address, now, address),
            )
            cursor.execute(
                "INSERT INTO payout_address_audit (address, old_eth_address, new_eth_address, envelope_hash, changed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (address, old_eth, eth_address, env_hash, now),
            )
            result = {
                "address": address,
                "status": "payout_set",
                "eth_address": eth_address,
                "previous_eth_address": old_eth,
                "applies_to": "orders placed after this claim",
                "next_nonce": envelope["account_nonce"] + 1,
            }
            conn.commit()
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError):
            conn.rollback()
            logger.exception("Payout address claim failed")
            self.send_json_response({"error": "Payout address claim failed"}, status=503)  # type: ignore[attr-defined]
            return
        finally:
            conn.close()
        self.send_json_response(result)  # type: ignore[attr-defined]

    def handle_exchange_nodes(self) -> None:
        """GET /api/exchange/nodes — the participants board (design section 4/8)."""
        if not _signed_orders_required():
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        if _rate_limit_hit(f"read:{self._client_ip()}", _env_int("EXCHANGE_READS_PER_MIN", 60)):
            self.send_json_response({"error": "Rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        conn = connect_db(get_db_path())
        try:
            nodes = self._node_rows(conn)
        finally:
            conn.close()
        self.send_json_response({"nodes": nodes})  # type: ignore[attr-defined]

    def _node_rows(self, conn) -> list[dict]:
        cursor = conn.cursor()
        rows = cursor.execute(
            "SELECT address, label, status, registered_at, eth_address FROM node_registry ORDER BY label LIMIT ?",
            (_MAX_REGISTRY_ROWS,),
        ).fetchall()
        open_counts = dict(
            cursor.execute(
                "SELECT user_address, COUNT(*) FROM orders WHERE status = 'open' AND user_address IS NOT NULL GROUP BY user_address"
            ).fetchall()
        )
        watchlisted = self._watchlisted_addresses(cursor)
        return [
            {
                "label": label,
                # #2439: full values in the API — truncation is a display
                # concern; these addresses are deliberately public anyway.
                "address": address,
                "status": status,
                "registered_at": registered_at,
                "open_orders": open_counts.get(address, 0),
                "watchlisted": address in watchlisted,
                # ETH-8 phase 3 (dark): the node's signed payout address —
                # deliberately public on the participants board.
                "eth_address": eth_address,
            }
            for address, label, status, registered_at, eth_address in rows
        ]

    @staticmethod
    def _watchlisted_addresses(cursor) -> set:
        """Cancel-ratio flag (section 9): flag-only, never blocks an order.

        Flags an address once it has at least ``EXCHANGE_WATCHLIST_MIN_PLACEMENTS``
        placements (default 10 — a one-order-then-cancel user is normal) with
        cancels/placements strictly above ``EXCHANGE_CANCEL_RATIO`` (0.9) inside
        ``EXCHANGE_WATCHLIST_WINDOW_S`` seconds (default 24 h).
        """
        window_s = _env_int("EXCHANGE_WATCHLIST_WINDOW_S", 24 * 3600)
        cutoff = datetime.now(UTC).timestamp() - window_s
        cutoff_iso = datetime.fromtimestamp(cutoff, UTC).isoformat()
        # created_at is CURRENT_TIMESTAMP ('YYYY-MM-DD HH:MM:SS') while
        # cancelled_at is written as isoformat ('YYYY-MM-DDTHH:MM:SS+00:00').
        # Comparing either raw string to cutoff_iso mixes formats: ' ' < 'T'
        # silently excludes the whole cutoff calendar date (#2833). Normalize
        # both sides through SQLite datetime() — it parses space, T, offset,
        # and fractional-second forms into one comparable UTC string.
        placed = dict(
            cursor.execute(
                "SELECT user_address, COUNT(*) FROM orders WHERE user_address IS NOT NULL AND datetime(created_at) > datetime(?) GROUP BY user_address",
                (cutoff_iso,),
            ).fetchall()
        )
        # #3236: the numerator must count cancels OF the orders placed in
        # the window — both populations keyed by created_at — not every
        # cancel that happened to land inside the window. Otherwise bulk-
        # cancelling week-old orders inflates the ratio past 1 and flags a
        # node whose current orders were never cancelled.
        cancelled = dict(
            cursor.execute(
                "SELECT user_address, COUNT(*) FROM orders WHERE user_address IS NOT NULL AND cancelled_at IS NOT NULL AND datetime(created_at) > datetime(?) GROUP BY user_address",
                (cutoff_iso,),
            ).fetchall()
        )
        ratio = _env_decimal("EXCHANGE_CANCEL_RATIO", "0.9")
        min_placed = _env_int("EXCHANGE_WATCHLIST_MIN_PLACEMENTS", 10)
        flagged = {
            addr
            for addr, placed_count in placed.items()
            if placed_count >= min_placed and Decimal(cancelled.get(addr, 0)) / placed_count > ratio
        }
        for addr in sorted(flagged - _WATCHLIST_LOGGED):
            logger.warning("exchange watchlist: %s flagged (cancel ratio > %s in %ss window)", addr, ratio, window_s)
            _note_watchlist_logged(addr)
        return flagged

    # ── ETH-8 phase 3 (dark): internal settlement endpoint ───────────────
    # The wallet bridge's settlement monitor is the ONLY non-exchange writer
    # of exchange.db — and it writes through this endpoint, never SQL. Raw
    # peer must be loopback (the service binds 127.0.0.1 by default and
    # nginx does not proxy this path; the wire-peer check stays as
    # defense in depth for a future non-loopback bind), plus the existing
    # EXCHANGE_API_KEY. Flag unset → 503 retryable, never 404 — a 404 is
    # indistinguishable from a missing order and the monitor would refund
    # the lock. Every event applies inside its own BEGIN IMMEDIATE and is
    # idempotent: re-posting a known fact is a no-op, never an error.

    def _raw_peer_ip(self) -> str:
        """The socket peer — never proxy headers. This endpoint trusts only
        the wire address."""
        peer = getattr(self, "client_address", None)
        if isinstance(peer, (tuple, list)) and peer:
            return str(peer[0])
        return ""

    def _peer_is_loopback(self) -> bool:
        import ipaddress

        try:
            addr = ipaddress.ip_address(self._raw_peer_ip())
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address):
            mapped = addr.ipv4_mapped
            if mapped is not None:
                addr = mapped
        return addr.is_loopback
