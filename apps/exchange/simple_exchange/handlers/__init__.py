"""Handler package — assembles ExchangeAPIHandler from domain mixins."""

import urllib.parse

from .base import BaseHandler
from .bridge import BridgeMixin
from .exchange import ExchangeMixin
from .market import MarketMixin


class ExchangeAPIHandler(BaseHandler, MarketMixin, ExchangeMixin, BridgeMixin):
    """Main exchange API handler — dispatches to domain mixin methods."""

    def _get_service_routes(self, path: str) -> bool:
        if path in ("/health", "/api/health"):
            self.health_check()
        elif path in ("/ready", "/api/ready"):
            self.ready_check()
        elif path == "/metrics":
            self.handle_metrics()
        else:
            return False
        return True

    def _get_api_routes(self, path: str, parsed) -> bool:
        if path.startswith("/api/trades/recent"):
            self.get_recent_trades(parsed)
        elif path.startswith("/api/orders/orderbook"):
            self.get_orderbook()
        elif path.startswith("/api/wallet/balance"):
            self.handle_wallet_balance()
        elif path in ("/api/total-supply", "/api/treasury-balance"):
            self.handle_treasury_balance()
        elif path == "/api/exchange/nodes":
            # ETH-11 phase 2: participants board (registered/seeded nodes).
            self.handle_exchange_nodes()
        elif path == "/api/exchange/my-orders":
            self.handle_my_orders(parsed)
        else:
            return False
        return True

    def _get_market_routes(self, path: str, parsed) -> bool:
        if path == "/v1/market/offers":
            self.handle_market_offers(parsed)
        elif path.startswith("/v1/market/offers/"):
            self.handle_market_offer(path)
        elif path == "/v1/market/orders":
            self.handle_market_orders(parsed)
        else:
            return False
        return True

    def _get_bridge_routes(self, path: str, parsed) -> bool:
        if path in ("/v1/cross-chain/rates", "/cross-chain/rates"):
            self.handle_cross_chain_rates()
        elif path == "/v1/bridge/price":
            self.handle_bridge_price(parsed)
        elif path == "/v1/bridge/status":
            self.handle_bridge_status(None)
        elif path.startswith("/v1/bridge/status/"):
            self.handle_bridge_status(path.split("/")[-1])
        elif path == "/v1/bridge/deposits":
            self.handle_bridge_deposits(parsed)
        elif path.startswith("/v1/bridge/deposit/"):
            self.handle_bridge_deposit_detail(path.split("/")[-1])
        else:
            return False
        return True

    def do_GET(self):
        """Handle GET requests"""
        # Validate path to prevent SSRF
        if not self.path or self.path.startswith(("//", "\\\\", "..")):
            self.send_error(400, "Invalid path")
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if (
            self._get_service_routes(path)
            or self._get_api_routes(path, parsed)
            or self._get_market_routes(path, parsed)
            or self._get_bridge_routes(path, parsed)
        ):
            return
        if path == "/v1/exchange/history":
            self.handle_exchange_history(parsed)
        elif path == "/exchange/price.json":
            self.handle_exchange_price_json()
        else:
            self.send_error(404, "Not Found")

    def _post_api_route(self, path: str) -> bool:
        """Dispatch the /api/* POST routes. Returns True when one handled
        the request; False leaves routing to the caller."""
        if path == "/api/orders":
            self.handle_place_order()
        elif path.startswith("/api/orders/") and path.endswith("/cancel"):
            # ETH-11 phase 2: signed cancel — POST /api/orders/<id>/cancel.
            self.handle_cancel_order(path[len("/api/orders/") : -len("/cancel")].rstrip("/"))
        elif path == "/api/exchange/nodes/register":
            # Node registration: a seeded row claims its label by signature.
            self.handle_node_register()
        elif path == "/api/exchange/nodes/payout":
            # ETH-8 phase 3 (dark): signed payout-address claim — exists only
            # under EXCHANGE_SETTLEMENT_ENABLED, else 404 like any unknown path.
            self.handle_set_payout()
        elif path == "/api/internal/exchange-settlement":
            # ETH-8 phase 3 (dark): the wallet bridge's only write path into
            # exchange.db — loopback raw peer + EXCHANGE_API_KEY, flag-gated
            # (503 when off so the monitor retries rather than reading it as
            # a missing order).
            self.handle_internal_settlement()
        elif path == "/api/wallet/connect":
            self.handle_wallet_connect()
        else:
            return False
        return True

    def _post_versioned_exchange_route(self, path: str) -> bool:
        """Versioned spellings of the public mutating surface (#1573): the
        signed-order routes are also served under /v1/exchange/* per the
        repo's /v1/<domain> convention. /api/internal/* and
        /api/wallet/connect stay unversioned (internal/daemon-facing)."""
        if path == "/v1/exchange/orders":
            self.handle_place_order()
        elif path.startswith("/v1/exchange/orders/") and path.endswith("/cancel"):
            self.handle_cancel_order(path[len("/v1/exchange/orders/") : -len("/cancel")].rstrip("/"))
        elif path == "/v1/exchange/nodes/register":
            self.handle_node_register()
        elif path == "/v1/exchange/nodes/payout":
            self.handle_set_payout()
        else:
            return False
        return True

    def do_POST(self):
        """Handle POST requests"""
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if self._post_api_route(path) or self._post_versioned_exchange_route(path):
            return
        if path == "/v1/market/offers":
            self.handle_market_create_offer()
        elif path.startswith("/v1/market/offers/") and path.endswith("/book"):
            self.handle_market_book_offer(path)
        elif path == "/v1/bridge/deposit":
            self.handle_bridge_deposit()
        elif path == "/v1/bridge/withdraw":
            self.handle_bridge_withdraw()
        elif path == "/v1/bridge/estimate":
            self.handle_bridge_estimate()
        else:
            self.send_error(404, "Not Found")

    def do_HEAD(self):
        """HEAD routes like GET (#3232); the FastAPI adapter strips the body."""
        self.do_GET()

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/v1/market/orders/"):
            self.handle_market_delete_order(parsed)
        elif path.startswith("/v1/market/offers/"):
            self.handle_market_delete_offer(parsed)
        else:
            self.send_error(404, "Not Found")


__all__ = ["BaseHandler", "ExchangeAPIHandler"]
