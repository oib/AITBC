"""
Ethereum RPC client for AITBC bridge operations.
Supports public endpoints (Infura, Alchemy, Cloudflare) with automatic fallback.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import os
import time
from dataclasses import dataclass, field
from typing import Any

from aitbc import get_logger
from aitbc.url_redact import redact_text, redact_url

logger = get_logger(__name__)

# Public fallback RPC endpoints (no API key required)
# NOTE: Most public RPCs now require API keys. Set ETH_RPC_URL, INFURA_API_KEY,
# or ALCHEMY_API_KEY environment variables for reliable connectivity.
_PUBLIC_MAINNET_RPCS = [
    "https://ethereum.publicnode.com",
    "https://1rpc.io/eth",
]
_PUBLIC_SEPOLIA_RPCS = [
    "https://ethereum-sepolia.publicnode.com",
    "https://1rpc.io/sepolia",
]

# Chain-id ↔ network-name maps (#3096): consumers pass str(chain_id)
# (e.g. "1", "11155111") while get_rpc_urls historically keyed on the
# literal "mainnet" — a mainnet client silently got Sepolia endpoints.
_CHAIN_ID_TO_NETWORK = {
    "1": "mainnet",
    "11155111": "sepolia",
    "5": "goerli",
    "17000": "holesky",
}
_NETWORK_TO_CHAIN_ID = {name: int(chain_id) for chain_id, name in _CHAIN_ID_TO_NETWORK.items()}


def _resolve_network_name(network: str) -> str:
    """Map a chain-id string to its network name; names pass through."""
    return _CHAIN_ID_TO_NETWORK.get(str(network).strip(), network)


def _expected_chain_id(network: str) -> int | None:
    """The chain id a network name/id implies, or None when unknown."""
    resolved = _resolve_network_name(network)
    if resolved in _NETWORK_TO_CHAIN_ID:
        return _NETWORK_TO_CHAIN_ID[resolved]
    try:
        return int(str(network).strip())
    except ValueError:
        return None


@dataclass
class EthereumConfig:
    """Configuration for Ethereum RPC connection."""

    network: str = field(default_factory=lambda: os.getenv("ETH_NETWORK", "sepolia"))
    rpc_url: str | None = field(default_factory=lambda: os.getenv("ETH_RPC_URL"))
    infura_key: str | None = field(default_factory=lambda: os.getenv("INFURA_API_KEY"))
    alchemy_key: str | None = field(default_factory=lambda: os.getenv("ALCHEMY_API_KEY"))
    timeout: int = field(default_factory=lambda: int(os.getenv("ETH_RPC_TIMEOUT", "10")))
    max_retries: int = 3

    def get_rpc_urls(self) -> list[str]:
        """Return ordered list of RPC URLs to try."""
        urls: list[str] = []
        # Consumers pass str(chain_id); resolve to the network name first so
        # "1" gets mainnet endpoints, not the Sepolia fallback (#3096).
        network = _resolve_network_name(self.network)

        if self.rpc_url:
            urls.append(self.rpc_url)

        if self.infura_key:
            urls.append(f"https://{network}.infura.io/v3/{self.infura_key}")

        if self.alchemy_key:
            net = "eth-mainnet" if network == "mainnet" else f"eth-{network}"
            urls.append(f"https://{net}.g.alchemy.com/v2/{self.alchemy_key}")

        if network == "mainnet":
            urls.extend(_PUBLIC_MAINNET_RPCS)
        elif network == "sepolia":
            urls.extend(_PUBLIC_SEPOLIA_RPCS)

        return urls


class EthereumRPCClient:
    """
    Lightweight Ethereum JSON-RPC client for AITBC bridge operations.
    Uses web3.py with automatic endpoint fallback.
    """

    def __init__(self, config: EthereumConfig | None = None):
        self.config = config or EthereumConfig()
        self._w3: Any = None
        self._connected_url: str | None = None

    def _get_web3(self) -> Any:
        """Lazy-initialize Web3 connection, trying each RPC URL in order."""
        if self._w3 is not None:
            return self._w3

        try:
            from web3 import Web3
        except ImportError:
            raise RuntimeError("web3 package not installed: pip install web3") from None

        for url in self.config.get_rpc_urls():
            try:
                w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": self.config.timeout}))
                if w3.is_connected():
                    # Refuse an endpoint serving a different chain than the
                    # configured network/chain-id (#3096). Unreadable
                    # chain_id can't be proven wrong — accept it.
                    expected = _expected_chain_id(self.config.network)
                    if expected is not None:
                        try:
                            actual = int(w3.eth.chain_id)
                        # unreadable chain id cannot be proven a mismatch
                        except Exception:  # noqa: BLE001
                            actual = None
                        if actual is not None and actual != expected:
                            logger.debug(
                                "RPC endpoint chain_id mismatch: url=%s expected=%s actual=%s",
                                redact_url(url),
                                expected,
                                actual,
                            )
                            continue
                    self._w3 = w3
                    self._connected_url = url
                    logger.info("Connected to Ethereum RPC: url=%s network=%s", redact_url(url), self.config.network)
                    return w3
            # provider error types vary across web3 HTTP backends (httpx/requests); every endpoint must be tried
            except Exception as e:  # noqa: BLE001
                # Provider errors (httpx/requests) can re-embed the request URL —
                # the key — in their text, so redact inside the message too.
                logger.debug("RPC endpoint failed: url=%s error=%s", redact_url(url), redact_text(str(e)))
                continue

        raise ConnectionError(
            f"Could not connect to any Ethereum RPC endpoint for network '{self.config.network}'. "
            "Set ETH_RPC_URL, INFURA_API_KEY, or ALCHEMY_API_KEY environment variables."
        )

    @property
    def is_connected(self) -> bool:
        """Check if connected to Ethereum node."""
        try:
            return bool(self._get_web3().is_connected())
        # connectivity probe reports False on any failure
        except Exception as e:  # noqa: BLE001
            logger.debug("ethereum is_connected probe failed: %s", type(e).__name__)
            return False

    @property
    def connected_url(self) -> str | None:
        return self._connected_url

    def get_block_number(self) -> int:
        """Get the latest Ethereum block number."""
        return int(self._get_web3().eth.block_number)

    def get_balance(self, address: str) -> dict[str, Any]:
        """
        Get ETH balance for an address.
        Returns wei and ether values.
        """
        from web3 import Web3

        w3 = self._get_web3()
        checksum_addr = Web3.to_checksum_address(address)
        wei = w3.eth.get_balance(checksum_addr)
        return {
            "address": checksum_addr,
            "wei": wei,
            "ether": Decimal(Web3.from_wei(wei, "ether")),
            "network": self.config.network,
        }

    def get_block(self, block_identifier: int | str = "latest") -> dict[str, Any]:
        """Get block data by number or 'latest'/'earliest'/'pending'."""
        w3 = self._get_web3()
        block = w3.eth.get_block(block_identifier)
        return {
            "number": block.number,
            "hash": block.hash.hex(),
            "timestamp": block.timestamp,
            "transaction_count": len(block.transactions),
            "gas_used": block.gasUsed,
            "gas_limit": block.gasLimit,
        }

    def get_transaction(self, tx_hash: str) -> dict[str, Any] | None:
        """Get transaction data by hash."""
        from web3 import Web3

        w3 = self._get_web3()
        try:
            tx = w3.eth.get_transaction(tx_hash)
            return {
                "hash": tx.hash.hex(),
                "from": tx["from"],
                "to": tx.to,
                "value_wei": tx.value,
                "value_ether": Decimal(Web3.from_wei(tx.value, "ether")),
                "block_number": tx.blockNumber,
                "nonce": tx.nonce,
                "gas": tx.gas,
                "gas_price": tx.gasPrice,
            }
        # absent/failed lookup reports None
        except Exception as e:  # noqa: BLE001
            logger.debug("get_transaction(%s) failed: %s", tx_hash, type(e).__name__)
            return None

    @staticmethod
    def _ensure_0x_hex(value: str) -> str:
        s = value.strip()
        if not s:
            return "0x"
        if s.lower().startswith("0x"):
            return s if s.startswith("0x") else "0x" + s[2:]
        return "0x" + s

    @staticmethod
    def _serialize_receipt_log(log: Any) -> dict[str, Any]:
        topics = [EthereumRPCClient._ensure_0x_hex(t.hex() if hasattr(t, "hex") else str(t)) for t in log.topics]
        raw_data = log.data.hex() if hasattr(log.data, "hex") else str(log.data)
        data = EthereumRPCClient._ensure_0x_hex(raw_data)
        address = log.address if isinstance(log.address, str) else str(log.address)
        return {"address": address, "topics": topics, "data": data}

    def get_transaction_receipt(self, tx_hash: str) -> dict[str, Any] | None:
        """Get transaction receipt (includes confirmation status)."""
        w3 = self._get_web3()
        try:
            receipt = w3.eth.get_transaction_receipt(tx_hash)
            if receipt is None:
                return None
            tx = w3.eth.get_transaction(tx_hash)
            to_addr = tx.get("to") if tx is not None else None
            from_addr = tx.get("from") if tx is not None else None
            chain_id = int(w3.eth.chain_id)
            log_entries = [self._serialize_receipt_log(log) for log in receipt.logs]
            return {
                "hash": tx_hash,
                "block_number": receipt.blockNumber,
                "status": receipt.status,  # 1 = success, 0 = failure
                "confirmed": receipt.status == 1,
                "gas_used": receipt.gasUsed,
                "contract_address": receipt.contractAddress,
                "from": from_addr,
                "to": to_addr,
                "chainId": chain_id,
                "log_entries": log_entries,
                "logs": len(receipt.logs),
            }
        # absent/failed lookup reports None
        except Exception as e:  # noqa: BLE001
            logger.debug("get_transaction_receipt(%s) failed: %s", tx_hash, type(e).__name__)
            return None

    def get_gas_price(self) -> dict[str, Any]:
        """Get current gas price in wei and gwei."""
        from web3 import Web3

        w3 = self._get_web3()
        wei = w3.eth.gas_price
        return {
            "wei": wei,
            "gwei": Decimal(Web3.from_wei(wei, "gwei")),
        }

    def call_contract(
        self,
        contract_address: str,
        abi: list,
        function_name: str,
        args: list | None = None,
        block_identifier: int | str | None = None,
    ) -> Any:
        """Call a read-only contract function.

        ``block_identifier`` pins the read to a specific block number, hash, or
        tag (e.g. ``"latest"``). Pinned reads are required for energy-rate
        provenance so a quote's inputs cannot be silently replaced between
        quote creation and funding. Existing callers that omit the argument
        keep the previous default behaviour.
        """
        from web3 import Web3

        w3 = self._get_web3()
        checksum = Web3.to_checksum_address(contract_address)
        contract = w3.eth.contract(address=checksum, abi=abi)
        fn = contract.functions[function_name]
        call_kwargs: dict[str, Any] = {}
        if block_identifier is not None:
            call_kwargs["block_identifier"] = block_identifier
        return fn(*(args or [])).call(**call_kwargs)

    def encode_function_call(
        self,
        abi: list,
        function_name: str,
        args: list | None = None,
    ) -> str:
        """Encode a contract function call and return the hex calldata."""

        w3 = self._get_web3()
        contract = w3.eth.contract(abi=abi)
        fn = contract.functions[function_name]
        data = fn(*(args or []))._encode_transaction_data()
        # web3 >=7 returns an already-0x-prefixed HexStr; older releases
        # returned HexBytes whose .hex() yields the same prefixed string.
        return data if isinstance(data, str) else data.hex()

    def estimate_gas(self, transaction: dict[str, Any]) -> int:
        """Estimate gas for a transaction via ``eth_estimateGas``.

        Only ``from``/``to``/``data``/``value`` are forwarded; extra keys
        (gas, gasPrice, chainId, nonce, ...) are ignored. ``from`` and
        ``to`` are checksummed when non-empty strings.
        """
        from web3 import Web3

        try:
            estimate_tx: dict[str, Any] = {}
            for key in ("from", "to", "data", "value"):
                value = transaction.get(key)
                if value is None:
                    continue
                if key in ("from", "to") and isinstance(value, str) and value:
                    value = Web3.to_checksum_address(value)
                estimate_tx[key] = value
            w3 = self._get_web3()
            return int(w3.eth.estimate_gas(estimate_tx))
        except Exception as e:
            raise ValueError(f"Failed to estimate gas: {e}") from e

    def sign_transaction(self, tx: dict[str, Any], private_key: str) -> str:
        """Sign an EVM transaction and return the raw signed hex string.

        ``tx`` should contain ``to``, ``nonce``, ``gas``, ``gasPrice``,
        ``chainId``, ``data``, and ``value``. The ``from`` field is ignored
        (the signer is derived from ``private_key``).
        """
        from web3 import Web3

        w3 = self._get_web3()
        # web3 expects checksummed addresses for contract calls
        to = tx.get("to")
        if to and isinstance(to, str):
            tx = {**tx, "to": Web3.to_checksum_address(to)}
        signed = w3.eth.account.sign_transaction(tx, private_key)
        return str(signed.raw_transaction.hex())

    def send_raw_transaction(self, raw_tx_hex: str) -> str:
        """Submit a raw signed transaction and return the tx hash hex."""

        w3 = self._get_web3()
        if raw_tx_hex.startswith("0x"):
            raw_bytes = bytes.fromhex(raw_tx_hex[2:])
        else:
            raw_bytes = bytes.fromhex(raw_tx_hex)
        tx_hash = w3.eth.send_raw_transaction(raw_bytes)
        return str(tx_hash.hex())

    def wait_for_transaction(self, tx_hash: str, timeout: int = 120, poll_interval: int = 5) -> dict[str, Any] | None:
        """Poll for transaction confirmation up to timeout seconds."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            receipt = self.get_transaction_receipt(tx_hash)
            if receipt is not None:
                return receipt
            time.sleep(poll_interval)
        return None

    async def wait_for_transaction_async(
        self, tx_hash: str, timeout: int = 120, poll_interval: int = 5
    ) -> dict[str, Any] | None:
        """Non-blocking variant of ``wait_for_transaction`` for async callers."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            receipt = await asyncio.to_thread(self.get_transaction_receipt, tx_hash)
            if receipt is not None:
                return receipt
            await asyncio.sleep(poll_interval)
        return None

    def health_check(self) -> dict[str, Any]:
        """Return health status of the Ethereum RPC connection."""
        try:
            block = self.get_block_number()
            gas = self.get_gas_price()
            return {
                "status": "connected",
                "network": self.config.network,
                # Keyed gateway URLs carry the credential in the path — the
                # health payload must never echo more than scheme://host.
                "rpc_url": redact_url(self._connected_url),
                "latest_block": block,
                "gas_price_gwei": gas["gwei"],
            }
        # health endpoint reports disconnected on any failure
        except Exception as e:  # noqa: BLE001
            # Provider errors can re-embed the request URL — the key — in
            # their text, so the message goes through the same redaction the
            # connect loop uses.
            logger.debug("ethereum health check failed: %s", redact_text(str(e)))
            return {
                "status": "disconnected",
                "network": self.config.network,
                "error": redact_text(str(e)),
            }


# Global singleton — lazy-initialized
_client: EthereumRPCClient | None = None


def get_ethereum_client() -> EthereumRPCClient:
    """Get or create the global Ethereum RPC client singleton."""
    global _client
    if _client is None:
        _client = EthereumRPCClient()
    return _client
