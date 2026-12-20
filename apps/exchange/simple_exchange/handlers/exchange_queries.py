"""Read-side exchange handlers — order book, trades, my-orders, and
history/price.

Split out of ``exchange.py`` verbatim; ``ExchangeMixin`` in the facade
inherits this mixin so every method stays reachable (and patchable) as
``ExchangeMixin.<name>``.
"""

import sys
import time
import urllib.parse
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from aitbc.aitbc_logging import get_logger
from aitbc.utils.decimal import to_decimal as _to_decimal

if TYPE_CHECKING:
    from aitbc.oracles.price_oracle import PriceResult

# File-relative repo root — resolved from this file's location (no /opt/aitbc hardcode).
_REPO_ROOT = str(Path(__file__).resolve().parents[4])

from ..db import connect_db
from .base import _env_int, _rate_limit_hit
from .exchange_helpers import (
    _MAX_PAGE_ROWS,
    _MAX_REGISTRY_ROWS,
    _env_decimal,
    _settlement_enabled,
    _short_addr,
    _signed_orders_required,
    get_db_path,
)

logger = get_logger(__name__)


def _oracle_price(result) -> Decimal | None:
    """Finite Decimal price from an oracle PriceResult, else None.

    Oracle payloads can carry NaN/Infinity (Decimal(str(price)) accepts
    'nan'/'inf'), which would serialise to clients as the string 'NaN' and
    can raise DivisionByZero/InvalidOperation in derived-rate math (#2840).
    """
    if result is None:
        return None
    price = result.price
    if not isinstance(price, Decimal) or not price.is_finite():
        return None
    return price


def _mesh_price_results() -> dict[str, "PriceResult"] | None:
    """Coordinator mesh snapshot as oracle-shaped results (#4937).

    ETH/USD, ETH/EUR and AIT/USD come straight from the mesh; AIT/EUR and
    AIT/ETH are derived from that same snapshot so the public tape cannot
    diverge from the payout/quote pricing. None when the mesh source is
    unconfigured, incomplete or older than ``BRIDGE_PRICE_MAX_AGE``.
    """
    try:
        if _REPO_ROOT not in sys.path:
            sys.path.insert(0, _REPO_ROOT)
        from aitbc.oracles import mesh_oracle
        from aitbc.oracles.price_oracle import PriceResult

        prices = mesh_oracle.get_prices()
    except Exception:  # noqa: BLE001
        logger.exception("Mesh price oracle call failed")
        return None
    if not prices:
        return None
    eth_usd = prices.get("ETH/USD")
    eth_eur = prices.get("ETH/EUR")
    ait_usd = prices.get("AIT/USD")
    if eth_usd is None or eth_eur is None or ait_usd is None:
        return None
    max_age = _env_decimal("BRIDGE_PRICE_MAX_AGE", "7200")
    feed_age = max(eth_usd.age_seconds(), eth_eur.age_seconds(), ait_usd.age_seconds())
    if feed_age > max_age:
        logger.warning("Mesh price feed stale — using local oracle for display prices")
        return None

    def _result(base: str, quote: str, price: Decimal, mp) -> PriceResult:
        ts = mp.timestamp if mp.timestamp is not None else time.time()
        return PriceResult(base=base, quote=quote, price=price, source="mesh", timestamp=ts, raw={"mesh": True})

    return {
        "ETH/USD": _result("ETH", "USD", eth_usd.price, eth_usd),
        "ETH/EUR": _result("ETH", "EUR", eth_eur.price, eth_eur),
        "AIT/USD": _result("AIT", "USD", ait_usd.price, ait_usd),
        # Cross rates derived from the same snapshot — never a second source.
        "AIT/EUR": _result("AIT", "EUR", (ait_usd.price * eth_eur.price) / eth_usd.price, ait_usd),
        "AIT/ETH": _result("AIT", "ETH", ait_usd.price / eth_usd.price, ait_usd),
    }


class ExchangeQueriesMixin:
    """Order-book/trade reads, account reads, and price history."""

    def _registry_labels(self, cursor) -> dict[str, str]:
        """address -> label for registered/seeded nodes (display on the board)."""
        rows = cursor.execute(
            "SELECT address, label FROM node_registry WHERE status IN ('seeded', 'registered') LIMIT ?",
            (_MAX_REGISTRY_ROWS,),
        ).fetchall()
        return dict(rows)

    def get_recent_trades(self, parsed):
        """Get recent trades"""
        query = urllib.parse.parse_qs(parsed.query)
        try:
            limit = int(query.get("limit", [20])[0])
        except (TypeError, ValueError):
            limit = 20
        # Clamp: limit=-1 is SQLite "unlimited" and any huge value was an
        # unbounded read on a public endpoint (#1543).
        limit = max(1, min(limit, _MAX_PAGE_ROWS))

        conn = connect_db(get_db_path())
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, amount, price, total, created_at, buyer_address, seller_address, fee_ait
                FROM trades
                ORDER BY created_at DESC
                LIMIT ?
            """,
                (limit,),
            )
            # Fetch before _registry_labels: it runs another execute() on the
            # same cursor, which discards this result set — deferring
            # fetchall() until after it silently emptied the tape (present
            # since ETH-11 phase 2 added the label lookup).
            trade_rows = cursor.fetchall()
            labels = self._registry_labels(cursor)

            trades = []
            for row in trade_rows:
                buyer_addr, seller_addr = row[5], row[6]
                trades.append(
                    {
                        "id": row[0],
                        "amount": row[1],
                        "price": row[2],
                        "total": row[3],
                        "created_at": row[4],
                        "buyer_label": labels.get(buyer_addr) if buyer_addr else None,
                        "seller_label": labels.get(seller_addr) if seller_addr else None,
                        "buyer": _short_addr(buyer_addr),
                        "seller": _short_addr(seller_addr),
                        "fee_ait": row[7],
                    }
                )
        finally:
            conn.close()

        self.send_json_response(trades)  # type: ignore[attr-defined]

    def _orderbook_row(self, row, labels: dict, band: tuple | None) -> dict:
        """One ladder row plus the phase-2 annotations (node label, band flag)."""
        price_dec = _to_decimal(row[3])
        out_of_band = None
        if band is not None:
            out_of_band = not (band[0] <= price_dec <= band[1])
        # user_address is legacy free-text on pre-phase-2 rows — publish only a
        # registry label or a shortened 0x address, never arbitrary strings.
        raw_addr = row[9] if isinstance(row[9], str) and row[9].startswith("0x") else None
        return {
            "id": row[0],
            "order_type": row[1],
            "amount": row[2],
            "price": row[3],
            "total": row[4],
            "filled": row[5],
            "remaining": row[6],
            "status": row[7],
            "created_at": row[8],
            "node": labels.get(row[9]) or _short_addr(raw_addr),
            "expiry_height": row[10],
            "funded_state": row[11],
            "out_of_band": out_of_band,
        }

    def get_orderbook(self):
        """Get order book"""
        conn = connect_db(get_db_path())
        try:
            cursor = conn.cursor()
            labels = self._registry_labels(cursor)
            band = self._ait_eth_band()

            # Phase 3 (dark): under settlement the book shows only matchable
            # orders — an unfunded row must not inflate visible depth.
            funded_pred = "AND funded_state = 'funded'" if _settlement_enabled() else ""

            # #2832: hide expired-but-unswept rows from visible depth —
            # the lazy sweep only runs inside match transactions, so a
            # quiet book could display dead orders as live. Best-effort:
            # a dead RPC shows the book unfiltered rather than 503ing.
            head = self._chain_head_height()
            expiry_pred = "AND (expiry_height IS NULL OR expiry_height > ?)" if isinstance(head, int) else ""
            book_params: tuple = (head,) if expiry_pred else ()

            # Sell orders — integer ticks sort; TEXT '10' would sort below '2'.
            # funded_pred is a fixed literal fragment, never input
            cursor.execute(
                f"""
                SELECT id, order_type, amount, price, total, filled, remaining, status, created_at,
                       user_address, expiry_height, funded_state
                FROM orders
                WHERE order_type = 'SELL' AND status = 'open' {funded_pred} {expiry_pred}
                ORDER BY price_ticks ASC, id ASC
                LIMIT 20
            """,  # nosec # fixed literal fragments, values bound
                book_params,
            )
            sells = [self._orderbook_row(row, labels, band) for row in cursor.fetchall()]

            # Buy orders — integer ticks, then id for deterministic FIFO ties.
            # same fixed fragment
            cursor.execute(
                f"""
                SELECT id, order_type, amount, price, total, filled, remaining, status, created_at,
                       user_address, expiry_height, funded_state
                FROM orders
                WHERE order_type = 'BUY' AND status = 'open' {funded_pred} {expiry_pred}
                ORDER BY price_ticks DESC, id ASC
                LIMIT 20
            """,  # nosec # fixed literal fragments, values bound
                book_params,
            )
            buys = [self._orderbook_row(row, labels, band) for row in cursor.fetchall()]
        finally:
            conn.close()

        # Per-level depth sums for the ladder (design section 8). Aggregation
        # happens in Python on the already-fetched rows — the tick math is
        # exact and the 20-row page size keeps it trivial.
        response: dict = {"buys": buys, "sells": sells, "levels": {"bids": [], "asks": []}}
        if band is not None:
            response["price_band"] = {"low": str(band[0]), "high": str(band[1])}
        for side_key, rows in (("bids", buys), ("asks", sells)):
            depth: dict[str, dict] = {}
            for row in rows:
                level = depth.setdefault(row["price"], {"price": row["price"], "depth": Decimal(0)})
                level["depth"] += _to_decimal(row["remaining"])
            response["levels"][side_key] = [
                {"price": lvl["price"], "depth": format(lvl["depth"], "f")} for lvl in depth.values()
            ]
        self.send_json_response(response)  # type: ignore[attr-defined]

    def handle_my_orders(self, parsed) -> None:
        """GET /api/exchange/my-orders?addr= — one wallet's orders + next nonce."""
        if not _signed_orders_required():
            self.send_error(404, "Not Found")  # type: ignore[attr-defined]
            return
        if _rate_limit_hit(f"read:{self._client_ip()}", _env_int("EXCHANGE_READS_PER_MIN", 60)):
            self.send_json_response({"error": "Rate limit reached"}, status=429)  # type: ignore[attr-defined]
            return
        query = urllib.parse.parse_qs(parsed.query)
        raw_addr = (query.get("addr") or [""])[0]
        if not raw_addr:
            self.send_json_response({"error": "addr parameter required"}, status=400)  # type: ignore[attr-defined]
            return
        from aitbc.crypto.signature_recovery import canonical_address

        address = canonical_address(raw_addr)
        conn = connect_db(get_db_path())
        try:
            cursor = conn.cursor()
            registry = cursor.execute("SELECT label, status FROM node_registry WHERE address = ?", (address,)).fetchone()
            # total rides along unexposed — the BUY funding block needs it.
            settlement = _settlement_enabled()
            orders = []
            for row in cursor.execute(
                "SELECT id, order_type, amount, price, filled, remaining, status, created_at,"
                " expiry_height, funded_state, total FROM orders WHERE user_address = ?"
                " ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, id DESC LIMIT 100",
                (address,),
            ).fetchall():
                order = {
                    "id": row[0],
                    "order_type": row[1],
                    "amount": row[2],
                    "price": row[3],
                    "filled": row[4],
                    "remaining": row[5],
                    "status": row[6],
                    "created_at": row[7],
                    "expiry_height": row[8],
                    "funded_state": row[9],
                }
                # CLI-1: under settlement an open unfunded row carries its
                # funding instruction so 'order fund' can re-read it; flag-off
                # responses stay byte-identical (no 'funding' key at all).
                if settlement and order["status"] == "open" and order["funded_state"] == "unfunded":
                    order["funding"] = self._funding_block(cursor, {**order, "total": row[10]}, address)
                orders.append(order)
            next_nonce = self._expected_nonce(cursor, address)
        finally:
            conn.close()
        self.send_json_response(  # type: ignore[attr-defined]
            {
                "address": address,
                "label": registry[0] if registry else None,
                "registered": bool(registry and registry[1] == "registered"),
                "next_nonce": next_nonce,
                "orders": orders,
            }
        )

    def handle_exchange_history(self, parsed):
        """GET /v1/exchange/history — return current ETH and AIT prices for USD and EUR"""
        try:
            import sys

            # #3896: insert once — an unconditional insert per request grows
            # sys.path by one duplicate entry every call.
            if _REPO_ROOT not in sys.path:
                sys.path.insert(0, _REPO_ROOT)
            eth_usd: PriceResult | None
            eth_eur: PriceResult | None
            ait_usd: PriceResult | None
            ait_eur: PriceResult | None
            mesh = _mesh_price_results()
            if mesh is not None:
                eth_usd = mesh["ETH/USD"]
                eth_eur = mesh["ETH/EUR"]
                ait_usd = mesh["AIT/USD"]
                ait_eur = mesh["AIT/EUR"]
            else:
                from aitbc.oracles.price_oracle import get_price_oracle

                oracle = get_price_oracle()
                eth_usd = oracle.get_price("ETH", "USD")
                eth_eur = oracle.get_price("ETH", "EUR")
                ait_usd = oracle.get_price("AIT", "USD")
                ait_eur = oracle.get_price("AIT", "EUR")

            eth_usd_p = _oracle_price(eth_usd)
            eth_eur_p = _oracle_price(eth_eur)
            ait_usd_p = _oracle_price(ait_usd)
            ait_eur_p = _oracle_price(ait_eur)

            # Fallback: derive AIT/EUR from USD if oracle didn't return it directly
            ait_eur_price = ait_eur_p
            if (
                ait_eur_price is None
                and eth_usd_p is not None
                and eth_usd_p > 0
                and eth_eur_p is not None
                and ait_usd_p is not None
            ):
                ait_eur_price = (ait_usd_p * eth_eur_p) / eth_usd_p

            # Calculate ETH/AIT rate — denominator must be a positive finite
            # price; None (not 0) when unpriceable — a numeric 0 reads as a
            # real rate (#3238).
            eth_ait_rate = (
                (eth_usd_p / ait_usd_p) if eth_usd_p is not None and ait_usd_p is not None and ait_usd_p > 0 else None
            )

            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "success": True,
                    "current": {
                        "eth_usd": eth_usd_p,
                        "ait_usd": ait_usd_p,
                        "eth_eur": eth_eur_p,
                        "ait_eur": ait_eur_price,
                        "eth_ait_rate_usd": eth_ait_rate,
                        "timestamp": eth_usd.timestamp if eth_usd else None,
                    },
                    "history": [],
                }
            )
        except Exception:
            logger.exception("Exchange history request failed")
            self.send_json_response({"success": False, "error": "Exchange history unavailable"}, status=500)  # type: ignore[attr-defined]

    def handle_exchange_price_json(self):
        """GET /exchange/price.json — return AIT price in USD, EUR, and ETH equivalent"""
        try:
            import sys

            if _REPO_ROOT not in sys.path:
                sys.path.insert(0, _REPO_ROOT)
            ait_usd: PriceResult | None
            ait_eur: PriceResult | None
            ait_eth: PriceResult | None
            eth_eur: PriceResult | None
            mesh = _mesh_price_results()
            if mesh is not None:
                ait_usd = mesh["AIT/USD"]
                ait_eur = mesh["AIT/EUR"]
                ait_eth = mesh["AIT/ETH"]
                eth_eur = mesh["ETH/EUR"]
            else:
                from aitbc.oracles.price_oracle import get_price_oracle

                oracle = get_price_oracle()
                ait_usd = oracle.get_price("AIT", "USD")
                ait_eur = oracle.get_price("AIT", "EUR")
                ait_eth = oracle.get_price("AIT", "ETH")
                eth_eur = oracle.get_price("ETH", "EUR")

            ait_usd_p = _oracle_price(ait_usd)
            ait_eur_p = _oracle_price(ait_eur)
            ait_eth_p = _oracle_price(ait_eth)
            eth_eur_p = _oracle_price(eth_eur)

            if ait_usd_p is not None or ait_eur_p is not None:
                src = ait_usd if ait_usd_p is not None else ait_eur
                self.send_json_response(  # type: ignore[attr-defined]
                    {
                        "price_usd": ait_usd_p,
                        "price_eur": ait_eur_p,
                        "price_eth": ait_eth_p,
                        "eth_eur": eth_eur_p,
                        "currency": "USD",
                        "timestamp": src.timestamp,  # type: ignore[union-attr]
                        "source": src.source,  # type: ignore[union-attr]
                    }
                )
            else:
                self.send_json_response({"error": "Price unavailable"}, status=503)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("AIT price fetch failed")
            self.send_json_response({"error": "Price unavailable"}, status=503)  # type: ignore[attr-defined]
