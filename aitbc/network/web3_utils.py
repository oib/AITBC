"""
Web3 utilities for AITBC
Provides Ethereum blockchain interaction utilities using web3.py
"""

import importlib.util
from decimal import Decimal

from aitbc.aitbc_logging import get_logger
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from aitbc.url_redact import redact_text, redact_url

if TYPE_CHECKING:
    from web3 import Web3
    from web3.middleware.proof_of_authority import (
        ExtraDataToPOAMiddleware as geth_poa_middleware,
    )
    from web3.types import HexStr, TxParams

# find_spec answers "is web3 installed" without importing it; the real
# import is deferred to _ensure_web3() so 'import aitbc.network' no longer
# pays ~0.5 s / ~30 MB for web3+eth_account on services that never touch
# an EVM chain. Kept a plain bool: callers and tests read it directly.
WEB3_AVAILABLE = importlib.util.find_spec("web3") is not None

logger = get_logger(__name__)


def _ensure_web3() -> None:
    """Import web3 on first use; flips WEB3_AVAILABLE False on failure so
    the caller's friendly ImportError path stays unchanged."""
    global WEB3_AVAILABLE
    if "Web3" in globals() or not WEB3_AVAILABLE:
        return
    try:
        from web3 import Web3 as _Web3
        from web3.middleware.proof_of_authority import ExtraDataToPOAMiddleware
    except ImportError:
        WEB3_AVAILABLE = False
        return
    globals()["Web3"] = _Web3
    globals()["geth_poa_middleware"] = ExtraDataToPOAMiddleware


def _prefixed_hex(value: Any) -> str:
    """Return ``value`` as 0x-prefixed hex.

    hexbytes 2.x ``.hex()`` returns bare hex (no ``0x``) and ``str()`` on a
    HexBytes yields a bytes repr, so neither is safe for hashes/data fields
    (#3105).
    """
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    text = str(value)
    return text if text.startswith("0x") else "0x" + text


def _redact_url_fragments(text: str, rpc_url: str) -> str:
    """Redact the sensitive path/query of ``rpc_url`` echoed without a scheme.

    requests/urllib3 transport errors (the dominant ``HTTPProvider`` failure
    shape) stringify as ``HTTPSConnectionPool(host='h', port=443): Max retries
    exceeded with url: /v3/KEY`` or ``url: /eth?api-key=KEY`` — the relative
    URL only, so neither the exact full-URL replace nor ``redact_text`` (which
    matches ``https?://``) catches them. Replace the path (when it is more
    than ``/``), the query (when non-empty), and the combined ``path?query``
    form, longest first so a combined echo is consumed before its parts.
    """
    try:
        parts = urlsplit(rpc_url.strip())
    except ValueError:
        return text
    path = parts.path or ""
    query = parts.query or ""
    if len(path) <= 1 and not query:
        return text
    rel = path + (f"?{query}" if query else "")
    if rel and rel != "/":
        text = text.replace(rel, "[redacted]")
    if len(path) > 1:
        text = text.replace(path, "[redacted]")
    if query:
        text = text.replace(query, "[redacted]")
    return text


def _exception_text(exc: BaseException, rpc_url: str | None = None) -> str:
    """Exception text safe to embed in a raised error or log line.

    ``web3``/httpx errors can echo the request URL — including provider
    keys carried in userinfo, query params, or the path (#3107) — so every
    http(s) URL is reduced to ``scheme://host[:port]`` and the exact
    configured URL is replaced outright (covers non-http schemes such as
    ``ws://`` that ``redact_text`` does not match). The URL's path/query
    fragments are also replaced so scheme-less transport-error echoes
    (``url: /v3/KEY``) cannot leak the key either.
    """
    text = str(exc)
    if rpc_url:
        text = text.replace(rpc_url, redact_url(rpc_url))
        text = _redact_url_fragments(text, rpc_url)
    return redact_text(text)


class Web3Client:
    """Web3 client wrapper for blockchain operations"""

    def __init__(self, rpc_url: str, timeout: int = 30):
        """Initialize Web3 client with RPC URL"""
        self.rpc_url = rpc_url
        _ensure_web3()
        if not WEB3_AVAILABLE:
            raise ImportError("web3 is required for blockchain operations. Install with: pip install web3")

        try:
            self.w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": timeout}))

            # Add POA middleware for chains like Polygon, BSC, etc.
            self.w3.middleware_onion.inject(geth_poa_middleware, layer=0)

            if not self.w3.is_connected():
                raise ConnectionError(f"Failed to connect to RPC endpoint: {redact_url(rpc_url)}")
        except Exception as e:
            # The chained exception can embed the raw URL (provider keys in
            # userinfo/query/path) — redact before it reaches logs/Sentry.
            raise ConnectionError(f"Failed to initialize Web3 client: {_exception_text(e, rpc_url)}") from e

    def get_eth_balance(self, address: str) -> str:
        """Get ETH balance in wei"""
        try:
            balance_wei = self.w3.eth.get_balance(cast("Any", address))
            return str(balance_wei)
        except Exception as e:
            raise ValueError(f"Failed to get ETH balance: {_exception_text(e, self.rpc_url)}") from e

    def get_token_balance(self, address: str, token_address: str) -> dict[str, Any]:
        """Get ERC-20 token balance"""
        try:
            # ERC-20 balanceOf function signature: 0x70a08231
            balance_of_signature = "0x70a08231"
            # Pad address to 32 bytes
            padded_address = address[2:].lower().zfill(64)
            call_data = balance_of_signature + padded_address

            result = self.w3.eth.call({"to": token_address, "data": cast("HexStr", f"0x{call_data}")})

            balance = int(result.hex(), 16)

            # Get token decimals
            decimals_signature = "0x313ce567"
            decimals_result = self.w3.eth.call({"to": token_address, "data": cast("HexStr", decimals_signature)})
            decimals = int(decimals_result.hex(), 16)

            # Get token symbol (optional, may fail for some tokens)
            try:
                symbol_signature = "0x95d89b41"
                symbol_result = self.w3.eth.call({"to": token_address, "data": cast("HexStr", symbol_signature)})
                symbol_bytes = bytes(symbol_result)
                symbol = symbol_bytes.rstrip(b"\x00").decode("utf-8")
            except (UnicodeDecodeError, ValueError):
                symbol = "TOKEN"

            return {"balance": str(balance), "decimals": decimals, "symbol": symbol}
        except Exception as e:
            raise ValueError(f"Failed to get token balance: {_exception_text(e, self.rpc_url)}") from e

    def get_gas_price(self) -> int:
        """Get current gas price in wei"""
        try:
            gas_price = self.w3.eth.gas_price
            return gas_price
        except Exception as e:
            raise ValueError(f"Failed to get gas price: {_exception_text(e, self.rpc_url)}") from e

    def get_gas_price_gwei(self) -> Decimal:
        """Get current gas price in Gwei"""
        try:
            gas_price_wei = self.get_gas_price()
            return Decimal(gas_price_wei) / Decimal(10**9)
        except Exception as e:
            raise ValueError(f"Failed to get gas price in Gwei: {_exception_text(e, self.rpc_url)}") from e

    def get_nonce(self, address: str) -> int:
        """Get transaction nonce for address"""
        try:
            nonce = self.w3.eth.get_transaction_count(cast("Any", address))
            return nonce
        except Exception as e:
            raise ValueError(f"Failed to get nonce: {_exception_text(e, self.rpc_url)}") from e

    def send_raw_transaction(self, signed_transaction: str) -> str:
        """Send raw transaction to blockchain"""
        try:
            tx_hash = self.w3.eth.send_raw_transaction(cast("HexStr", signed_transaction))
            return _prefixed_hex(tx_hash)
        except Exception as e:
            raise ValueError(f"Failed to send raw transaction: {_exception_text(e, self.rpc_url)}") from e

    def get_transaction_receipt(self, tx_hash: str) -> dict[str, Any] | None:
        """Get transaction receipt"""
        try:
            receipt = self.w3.eth.get_transaction_receipt(cast("Any", tx_hash))
            if receipt is None:
                return None  # type: ignore[unreachable]

            return {
                "status": receipt["status"],
                "blockNumber": hex(receipt["blockNumber"]),
                "blockHash": _prefixed_hex(receipt["blockHash"]),
                "gasUsed": hex(receipt["gasUsed"]),
                "effectiveGasPrice": hex(receipt["effectiveGasPrice"]),
                "logs": receipt["logs"],
            }
        except Exception as e:
            raise ValueError(f"Failed to get transaction receipt: {_exception_text(e, self.rpc_url)}") from e

    def get_transaction_by_hash(self, tx_hash: str) -> dict[str, Any]:
        """Get transaction by hash"""
        try:
            tx = self.w3.eth.get_transaction(cast("Any", tx_hash))
            return {
                "from": tx["from"],
                "to": tx["to"],
                "value": hex(tx["value"]),
                "data": _prefixed_hex(tx["input"]) if hasattr(tx["input"], "hex") else tx["input"],
                "nonce": tx["nonce"],
                "gas": tx["gas"],
                "gasPrice": hex(tx["gasPrice"]),
                "blockNumber": hex(tx["blockNumber"]) if tx["blockNumber"] else None,
            }
        except Exception as e:
            raise ValueError(f"Failed to get transaction by hash: {_exception_text(e, self.rpc_url)}") from e

    def estimate_gas(self, transaction: dict[str, Any]) -> int:
        """Estimate gas for transaction"""
        try:
            gas_estimate = self.w3.eth.estimate_gas(cast("TxParams", transaction))
            return gas_estimate
        except Exception as e:
            raise ValueError(f"Failed to estimate gas: {_exception_text(e, self.rpc_url)}") from e

    def get_block_number(self) -> int:
        """Get current block number"""
        try:
            return self.w3.eth.block_number
        except Exception as e:
            raise ValueError(f"Failed to get block number: {_exception_text(e, self.rpc_url)}") from e

    def _wallet_tx_entry(self, tx: dict[str, Any], block: dict[str, Any], address: str) -> dict[str, Any] | None:
        """One scanned transaction in wallet-history shape, or None when the
        tx does not touch ``address``. ``gasUsed`` comes from the receipt —
        ``tx["gas"]`` is the gas LIMIT, kept separately as ``gas`` (#3106)."""
        tx_from = str(tx["from"])
        tx_to = tx["to"]
        addr = address.lower()
        if tx_from.lower() != addr and not (tx_to and str(tx_to).lower() == addr):
            return None
        gas_used: str | None = None
        try:
            receipt = self.get_transaction_receipt(_prefixed_hex(tx["hash"]))
            if receipt is not None:
                gas_used = receipt.get("gasUsed")
        except ValueError:
            gas_used = None
        return {
            "hash": _prefixed_hex(tx["hash"]),
            "from": tx_from,
            "to": str(tx_to) if tx_to else None,
            "value": hex(tx["value"]),
            "blockNumber": hex(tx["blockNumber"]),
            "timestamp": block["timestamp"],
            "gasUsed": gas_used,
            "gas": hex(tx["gas"]),
        }

    def get_wallet_transactions(self, address: str, limit: int = 100) -> list[dict[str, Any]]:
        """Get wallet transactions (simplified implementation)"""
        try:
            # This is a simplified version - in production you'd want to use
            # event logs or a blockchain explorer API for this
            transactions: list[dict[str, Any]] = []
            current_block = self.get_block_number()

            # Look back at recent blocks for transactions from/to this address
            start_block = max(0, current_block - 1000)
            skipped_blocks: list[int] = []

            for block_num in range(current_block, start_block, -1):
                if len(transactions) >= limit:
                    break

                try:
                    block = self.w3.eth.get_block(block_num, full_transactions=True)
                    block_txs: list[dict[str, Any]] = cast("list[dict[str, Any]]", block["transactions"])
                    for tx in block_txs:
                        entry = self._wallet_tx_entry(tx, cast("dict[str, Any]", block), address)
                        if entry is not None:
                            transactions.append(entry)
                            if len(transactions) >= limit:
                                break
                except (KeyError, ValueError, AttributeError):
                    skipped_blocks.append(block_num)
                    continue

            if skipped_blocks:
                shown = skipped_blocks[:20]
                logger.warning(
                    "get_wallet_transactions skipped %d malformed block(s): %s%s",
                    len(skipped_blocks),
                    shown,
                    "…" if len(skipped_blocks) > len(shown) else "",
                )

            return transactions
        except Exception as e:
            raise ValueError(f"Failed to get wallet transactions: {_exception_text(e, self.rpc_url)}") from e


def create_web3_client(rpc_url: str, timeout: int = 30) -> Web3Client:
    """Factory function to create Web3 client"""
    return Web3Client(rpc_url, timeout)
