"""Handler package — assembles ExchangeAPIHandler from domain mixins."""

import urllib.parse

from .base import BaseHandler
from .exchange import ExchangeMixin


class ExchangeAPIHandler(BaseHandler, ExchangeMixin):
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
        elif path == "/api/exchange/nodes":
            # ETH-11 phase 2: participants board (registered/seeded nodes).
            self.handle_exchange_nodes()
        elif path == "/api/exchange/my-orders":
            self.handle_my_orders(parsed)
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
        if self._get_service_routes(path) or self._get_api_routes(path, parsed):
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
        else:
            return False
        return True

    def _post_versioned_exchange_route(self, path: str) -> bool:
        """Versioned spellings of the public mutating surface (#1573): the
        signed-order routes are also served under /v1/exchange/* per the
        repo's /v1/<domain> convention. /api/internal/* stays unversioned
        (internal/daemon-facing)."""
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
        self.send_error(404, "Not Found")

    def do_HEAD(self):
        """HEAD routes like GET (#3232); the FastAPI adapter strips the body."""
        self.do_GET()

    def do_DELETE(self):
        self.send_error(404, "Not Found")


__all__ = ["BaseHandler", "ExchangeAPIHandler"]
