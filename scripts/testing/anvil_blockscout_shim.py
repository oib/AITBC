#!/usr/bin/env python3
"""Blockscout ``/api/v2``-compatible shim over an Ethereum JSON-RPC endpoint.

``aitbc eth transfers`` reads a Blockscout-compatible explorer
(``--explorer-url``); meshes without egress or a Blockscout instance (the
A2 sandbox's anvil chain, #4127) have nothing to point it at. This shim
serves the two endpoints the CLI consumes —

    GET /api/v2/addresses/{addr}/transactions?filter=to|from
    GET /api/v2/addresses/{addr}/internal-transactions

— by scanning blocks from the configured JSON-RPC (anvil
``eth_getBlockByNumber`` with full transactions + ``eth_getTransactionReceipt``
for status/gas). Items are returned newest-first in a single page
(``next_page_params: null``); anvil dev chains are small enough that
pagination is unnecessary.

Internal transactions are always an empty page: anvil exposes no trace
API, and plain value transfers (what the sandbox legs exercise) have none.
Contract-internal value moves are therefore invisible to this shim —
fine for a dev-chain fixture, wrong for production forensics.

Usage:

    python3 scripts/testing/anvil_blockscout_shim.py \
        --rpc-url http://127.0.0.1:8545 --port 8080

Then: ``aitbc eth transfers --explorer-url http://127.0.0.1:8080``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

_MAX_BLOCKS = 100_000  # sanity bound for the scan; anvil dev chains are tiny


class RpcError(RuntimeError):
    """The backing JSON-RPC endpoint failed or returned an error."""


class EthRpc:
    """Minimal Ethereum JSON-RPC client (stdlib only)."""

    def __init__(self, url: str, timeout: float = 30.0) -> None:
        self.url = url
        self.timeout = timeout

    def call(self, method: str, params: list[Any]) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            # urlopen to an operator-chosen dev RPC endpoint — not user input.
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                payload = json.load(resp)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            raise RpcError(f"{method} against {self.url}: {exc}") from exc
        if payload.get("error"):
            raise RpcError(f"{method} error: {payload['error']}")
        return payload.get("result")

    def block_number(self) -> int:
        result = self.call("eth_blockNumber", [])
        return int(str(result), 16)

    def block(self, number: int) -> dict[str, Any] | None:
        return self.call("eth_getBlockByNumber", [hex(number), True])

    def receipt(self, tx_hash: str) -> dict[str, Any] | None:
        return self.call("eth_getTransactionReceipt", [tx_hash])


def _hex_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value), 16) if str(value).startswith("0x") else int(str(value))
    except (ValueError, TypeError):
        return None


def _iso_timestamp(block_ts: Any) -> str:
    ts = _hex_int(block_ts)
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def _norm_addr(value: Any) -> str:
    return str(value or "").lower()


def collect_address_txs(rpc: EthRpc, address: str, direction: str | None = None) -> list[dict[str, Any]]:
    """All transactions touching ``address``, newest first, as Blockscout v2 items.

    ``direction``: ``"to"`` (incoming only), ``"from"`` (outgoing only), or
    ``None`` (both). Self-transfers match both filters, as on Blockscout.
    """
    addr = address.lower()
    head = rpc.block_number()
    start = max(0, head - _MAX_BLOCKS + 1)
    items: list[dict[str, Any]] = []
    for n in range(head, start - 1, -1):
        block = rpc.block(n)
        if not block:
            continue
        ts = _iso_timestamp(block.get("timestamp"))
        block_number = _hex_int(block.get("number"))
        for tx in block.get("transactions") or []:
            if not isinstance(tx, dict):
                continue
            frm = _norm_addr(tx.get("from"))
            to = _norm_addr(tx.get("to"))
            if direction == "to" and to != addr:
                continue
            if direction == "from" and frm != addr:
                continue
            if direction is None and frm != addr and to != addr:
                continue
            receipt = rpc.receipt(tx.get("hash") or "") or {}
            status_hex = str(receipt.get("status") or "")
            contract_address = _norm_addr(receipt.get("contractAddress")) or None
            item: dict[str, Any] = {
                "block_number": block_number,
                "timestamp": ts,
                "from": {"hash": frm or None},
                "to": {"hash": to or None},
                "hash": tx.get("hash"),
                "value": str(_hex_int(tx.get("value")) or 0),
                "gas_used": str(_hex_int(receipt.get("gasUsed")) or 0),
                "gas_price": str(_hex_int(receipt.get("effectiveGasPrice")) or _hex_int(tx.get("gasPrice")) or 0),
                "status": "ok" if status_hex == "0x1" else "error",
                "method": None,
            }
            if contract_address:
                item["created_contract"] = {"hash": contract_address}
            items.append(item)
    items.sort(key=lambda i: (-(i["block_number"] or 0), i["hash"] or ""))
    return items


def make_handler(rpc: EthRpc) -> type[BaseHTTPRequestHandler]:
    """Build a request handler bound to ``rpc`` for ThreadingHTTPServer."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "anvil-blockscout-shim/1.0"

        def _send_json(self, code: int, doc: dict[str, Any]) -> None:
            body = json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/healthz":
                self._send_json(200, {"status": "ok"})
                return
            match = re.fullmatch(r"/api/v2/addresses/(0x[0-9a-fA-F]{40})/(transactions|internal-transactions)", path)
            if not match:
                self._send_json(404, {"message": "not found"})
                return
            addr, resource = match.group(1), match.group(2)
            try:
                if resource == "internal-transactions":
                    items: list[dict[str, Any]] = []
                else:
                    params = parse_qs(parsed.query)
                    direction = (params.get("filter") or [None])[0]
                    if direction not in (None, "to", "from"):
                        self._send_json(400, {"message": f"unsupported filter: {direction}"})
                        return
                    items = collect_address_txs(rpc, addr, direction)
            except RpcError as exc:
                self._send_json(502, {"message": str(exc)})
                return
            self._send_json(200, {"items": items, "next_page_params": None})

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"{self.address_string()} - {fmt % args}\n")

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rpc-url", default="http://127.0.0.1:8545", help="Ethereum JSON-RPC endpoint (anvil)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address")
    parser.add_argument("--port", type=int, default=8080, help="Bind port")
    args = parser.parse_args(argv)

    rpc = EthRpc(args.rpc_url)
    try:
        head = rpc.block_number()
    except RpcError as exc:
        print(f"cannot reach RPC {args.rpc_url}: {exc}", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.host, args.port), make_handler(rpc))
    print(f"anvil blockscout shim on http://{args.host}:{args.port} (backend {args.rpc_url}, head {head})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
