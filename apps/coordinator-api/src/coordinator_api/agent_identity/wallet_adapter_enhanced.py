"""
Enhanced Multi-Chain Wallet Adapter
Production-ready wallet adapter for cross-chain operations with advanced security and management
"""

import asyncio
import hashlib
import json
import os
import secrets
import threading
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, cast

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.crypto import derive_ethereum_address, encrypt_private_key, sign_transaction_data
from aitbc.network import AITBCHTTPClient, Web3Client
from aitbc.exceptions import AmbiguousRequestError, CircuitBreakerOpenError, NetworkError, RateLimitError
from aitbc_agent_core import get_active_brand

_brand = get_active_brand()

from ..contexts.agent_identity.domain.agent_identity import ChainType
from ..contexts.wallet.services.money import from_atomic_units, to_atomic_units, validate_positive_amount
from ..utils.rpc_parse import parse_account_nonce

logger = get_logger(__name__)

# Expected failure surface for the fail-closed helpers below: ops/data
# errors, lazy eth-* import failures, and AITBC RPC client errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862). The optional eth_keys signature-verification failures
# are folded in lazily by _ops_error_types() (#3884): the except-clause call
# is evaluated only when an exception propagates, and a real BadSignature /
# ValidationError can only be raised by a call that already imported the eth
# stack — resolving the types here keeps eth_keys/eth_utils/eth_hash out of
# this module's import graph while the fail-closed verify paths keep their
# old swallow-and-return-False behavior for malformed signatures.
_OPS_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    NetworkError,
    RateLimitError,
    CircuitBreakerOpenError,
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus the eth_keys signature-failure types when installed."""
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from eth_keys.exceptions import BadSignature as _EthBadSignature
            from eth_keys.exceptions import ValidationError as _EthValidationError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (_EthBadSignature, _EthValidationError)
    return _ops_error_types_cache


class WalletStatus(StrEnum):
    """Wallet status enumeration"""

    ACTIVE = "active"
    INACTIVE = "inactive"
    FROZEN = "frozen"
    SUSPENDED = "suspended"
    COMPROMISED = "compromised"


class TransactionStatus(StrEnum):
    """Transaction status enumeration"""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class SecurityLevel(StrEnum):
    """Security level for wallet operations"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    MAXIMUM = "maximum"


class EnhancedWalletAdapter(ABC):
    """Enhanced abstract base class for blockchain-specific wallet adapters"""

    def __init__(
        self, chain_id: int, chain_type: ChainType, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM
    ):
        self.chain_id = chain_id
        self.chain_type = chain_type
        self.rpc_url = rpc_url
        self.security_level = security_level
        self._connection_pool = None
        self._rate_limiter = None

    @abstractmethod
    async def create_wallet(self, owner_address: str, security_config: dict[str, Any]) -> dict[str, Any]:
        """Create a new secure wallet for the agent"""
        pass

    @abstractmethod
    async def get_balance(self, wallet_address: str, token_address: str | None = None) -> dict[str, Any]:
        """Get wallet balance with multi-token support"""
        pass

    @abstractmethod
    async def execute_transaction(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
        gas_limit: int | None = None,
        gas_price: int | None = None,
        private_key: str | None = None,
    ) -> dict[str, Any]:
        """Execute a transaction with enhanced security"""
        pass

    @abstractmethod
    async def get_transaction_status(self, transaction_hash: str) -> dict[str, Any]:
        """Get detailed transaction status"""
        pass

    @abstractmethod
    async def estimate_gas(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Estimate gas for transaction"""
        pass

    @abstractmethod
    async def validate_address(self, address: str) -> bool:
        """Validate blockchain address format"""
        pass

    @abstractmethod
    async def get_transaction_history(
        self,
        wallet_address: str,
        limit: int = 100,
        offset: int = 0,
        from_block: int | None = None,
        to_block: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get transaction history for wallet"""
        pass

    async def secure_sign_message(self, message: str, private_key: str) -> str:
        """Securely sign a message"""
        try:
            timestamp = str(int(datetime.now(UTC).timestamp()))
            nonce = secrets.token_hex(16)
            message_to_sign = f"{message}:{timestamp}:{nonce}"
            message_hash = hashlib.sha256(message_to_sign.encode()).hexdigest()
            signature = await self._sign_hash(message_hash, private_key)
            return {"signature": signature, "message": message, "timestamp": timestamp, "nonce": nonce, "hash": message_hash}  # type: ignore[return-value]
        except Exception as e:
            logger.error("Error signing message: %s", e)
            raise

    async def verify_signature(self, message: str, signature: str, address: str) -> bool:
        """Verify a message signature"""
        try:
            signature_data = json.loads(signature) if isinstance(signature, str) else signature
            message_to_verify = f"{message}:{signature_data['timestamp']}:{signature_data['nonce']}"
            message_hash = hashlib.sha256(message_to_verify.encode()).hexdigest()
            return await self._verify_signature(message_hash, signature_data["signature"], address)
        except _ops_error_types() as e:
            logger.error("Error verifying signature: %s", e)
            return False

    @abstractmethod
    async def _sign_hash(self, message_hash: str, private_key: str) -> str:
        """Sign a hash with private key (chain-specific implementation)"""
        pass

    @abstractmethod
    async def _verify_signature(self, message_hash: str, signature: str, address: str) -> bool:
        """Verify a signature (chain-specific implementation)"""
        pass


class EthereumWalletAdapter(EnhancedWalletAdapter):
    """Enhanced Ethereum wallet adapter with advanced security"""

    def __init__(self, chain_id: int, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(chain_id, ChainType.ETHEREUM, rpc_url, security_level)
        self.chain_id = chain_id
        self._web3_client = Web3Client(rpc_url)

    async def create_wallet(self, owner_address: str, security_config: dict[str, Any]) -> dict[str, Any]:
        """Create a new Ethereum wallet with enhanced security"""
        try:
            private_key = secrets.token_hex(32)
            address = await self._derive_address_from_private_key(private_key)
            wallet_data = {
                "address": address,
                "chain_id": self.chain_id,
                "chain_type": self.chain_type.value,
                "owner_address": owner_address,
                "security_level": self.security_level.value,
                "created_at": datetime.now(UTC).isoformat(),
                "status": WalletStatus.ACTIVE.value,
                "nonce": 0,
                "transaction_count": 0,
            }
            logger.info("Created Ethereum wallet %s for owner %s", address, owner_address)
            return wallet_data
        except Exception as e:
            logger.error("Error creating Ethereum wallet: %s", e)
            raise

    async def get_balance(self, wallet_address: str, token_address: str | None = None) -> dict[str, Any]:
        """Get wallet balance with multi-token support"""
        try:
            if not await self.validate_address(wallet_address):
                raise ValueError(f"Invalid Ethereum address: {wallet_address}")
            eth_balance_wei = int(await self._get_eth_balance(wallet_address))
            eth_balance = from_atomic_units(eth_balance_wei)
            result: dict[str, Any] = {
                "address": wallet_address,
                "chain_id": self.chain_id,
                "balance_wei": eth_balance_wei,
                "eth_balance": eth_balance,
                "token_balances": {},
                "last_updated": datetime.now(UTC).isoformat(),
            }
            if token_address:
                token_balance = await self._get_token_balance(wallet_address, token_address)
                token_balance_decimals = token_balance.get("decimals", 18)
                token_balance_atomic = int(token_balance["balance"])
                result["token_balances"][token_address] = {
                    "balance": token_balance_atomic,
                    "decimals": token_balance_decimals,
                    "symbol": token_balance.get("symbol", "TOKEN"),
                    "human_balance": from_atomic_units(token_balance_atomic, token_balance_decimals),
                }
            return result
        except Exception as e:
            logger.error("Error getting balance for %s: %s", wallet_address, e)
            raise

    async def execute_transaction(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
        gas_limit: int | None = None,
        gas_price: int | None = None,
        private_key: str | None = None,
    ) -> dict[str, Any]:
        """Execute an Ethereum transaction with enhanced security"""
        try:
            if not await self.validate_address(from_address) or not await self.validate_address(to_address):
                raise ValueError("Invalid addresses provided")
            if data and "private_key" in data:
                raise ValueError("Private key must not be supplied in transaction data")
            if not private_key:
                raise ValueError("Private key is required to sign the transaction")
            amount_wei = to_atomic_units(amount)
            if token_address:
                transaction_data = await self._create_erc20_transfer(from_address, to_address, token_address, amount_wei)
            else:
                transaction_data = {"from": from_address, "to": to_address, "value": hex(amount_wei), "data": "0x"}
            if data:
                transaction_data["data"] = data.get("hex", "0x")
            if not gas_limit:
                gas_estimate = await self.estimate_gas(from_address, to_address, amount, token_address, data)
                gas_limit = gas_estimate["gas_limit"]
            if not gas_price:
                gas_price = await self._get_gas_price()
            transaction_data.update(
                {
                    "gas": hex(gas_limit),
                    "gasPrice": hex(gas_price),
                    "nonce": await self._get_nonce(from_address),
                    "chainId": self.chain_id,
                }
            )
            signed_tx = await self._sign_transaction(transaction_data, private_key)
            tx_hash = await self._send_raw_transaction(signed_tx)
            result = {
                "transaction_hash": tx_hash,
                "from": from_address,
                "to": to_address,
                "amount": str(amount),
                "token_address": token_address,
                "gas_limit": gas_limit,
                "gas_price": gas_price,
                "status": TransactionStatus.PENDING.value,
                "created_at": datetime.now(UTC).isoformat(),
            }
            logger.info("Executed Ethereum transaction %s from %s to %s", tx_hash, from_address, to_address)
            return result
        except Exception as e:
            logger.error("Error executing Ethereum transaction: %s", e)
            raise

    async def get_transaction_status(self, transaction_hash: str) -> dict[str, Any]:
        """Get detailed transaction status"""
        try:
            receipt = await self._get_transaction_receipt(transaction_hash)
            if not receipt:
                tx_data = await self._get_transaction_by_hash(transaction_hash)
                return {
                    "transaction_hash": transaction_hash,
                    "status": TransactionStatus.PENDING.value,
                    "block_number": None,
                    "block_hash": None,
                    "gas_used": None,
                    "effective_gas_price": None,
                    "logs": [],
                    "created_at": datetime.now(UTC).isoformat(),
                }
            tx_data = await self._get_transaction_by_hash(transaction_hash)
            result = {
                "transaction_hash": transaction_hash,
                "status": TransactionStatus.COMPLETED.value if receipt["status"] == 1 else TransactionStatus.FAILED.value,
                "block_number": receipt.get("blockNumber"),
                "block_hash": receipt.get("blockHash"),
                "gas_used": int(receipt.get("gasUsed", 0), 16),
                "effective_gas_price": int(receipt.get("effectiveGasPrice", 0), 16),
                "logs": receipt.get("logs", []),
                "from": tx_data.get("from"),
                "to": tx_data.get("to"),
                "value": int(tx_data.get("value", "0x0"), 16),
                "created_at": datetime.now(UTC).isoformat(),
            }
            return result
        except Exception as e:
            logger.error("Error getting transaction status for %s: %s", transaction_hash, e)
            raise

    async def estimate_gas(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Estimate gas for transaction"""
        try:
            amount_wei = to_atomic_units(amount)
            if token_address:
                call_data = await self._create_erc20_transfer_call_data(to_address, token_address, amount_wei)
            else:
                call_data = {
                    "from": from_address,
                    "to": to_address,
                    "value": hex(amount_wei),
                    "data": data.get("hex", "0x") if data else "0x",
                }
            gas_estimate = await self._estimate_gas_call(call_data)
            gas_price_wei = await self._get_gas_price()
            gas_limit = int(gas_estimate, 16)
            estimated_cost_wei = gas_limit * gas_price_wei
            return {
                "gas_limit": gas_limit,
                "gas_price_wei": gas_price_wei,
                "gas_price_gwei": from_atomic_units(gas_price_wei, 9),
                "estimated_cost_eth": from_atomic_units(estimated_cost_wei),
                "estimated_cost_usd": Decimal("0"),
            }
        except Exception as e:
            logger.error("Error estimating gas: %s", e)
            raise

    async def validate_address(self, address: str) -> bool:
        """Validate Ethereum address format"""
        try:
            if not address.startswith("0x") or len(address) != 42:
                return False
            try:
                int(address, 16)
                return True
            except ValueError:
                return False
        except _ops_error_types():
            return False

    async def get_transaction_history(
        self,
        wallet_address: str,
        limit: int = 100,
        offset: int = 0,
        from_block: int | None = None,
        to_block: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get transaction history for wallet"""
        try:
            transactions = await self._get_wallet_transactions(wallet_address, limit, offset, from_block, to_block)
            formatted_transactions = []
            for tx in transactions:
                formatted_tx = {
                    "hash": tx.get("hash"),
                    "from": tx.get("from"),
                    "to": tx.get("to"),
                    "value": int(tx.get("value", "0x0"), 16),
                    "block_number": tx.get("blockNumber"),
                    "timestamp": tx.get("timestamp"),
                    "gas_used": int(tx.get("gasUsed") or "0x0", 16),
                    "status": TransactionStatus.COMPLETED.value,
                }
                formatted_transactions.append(formatted_tx)
            return formatted_transactions
        except Exception as e:
            logger.error("Error getting transaction history for %s: %s", wallet_address, e)
            raise

    async def _derive_address_from_private_key(self, private_key: str) -> str:
        """Derive Ethereum address from private key"""
        try:
            return derive_ethereum_address(private_key)
        except Exception as e:
            logger.error("Failed to derive address from private key: %s", e)
            raise

    async def _encrypt_private_key(self, private_key: str, security_config: dict[str, Any]) -> str:
        """Encrypt private key with security configuration"""
        try:
            password = security_config.get("encryption_password") or security_config.get("password")
            if not password or password in ("", "default_password"):
                raise ValueError("A non-default encryption password is required")
            return encrypt_private_key(private_key, password)
        except Exception as e:
            logger.error("Failed to encrypt private key: %s", e)
            raise

    async def _get_eth_balance(self, address: str) -> str:
        """Get ETH balance in wei"""
        try:
            return self._web3_client.get_eth_balance(address)
        except Exception as e:
            logger.error("Failed to get ETH balance: %s", e)
            raise

    async def _get_token_balance(self, address: str, token_address: str) -> dict[str, Any]:
        """Get ERC-20 token balance"""
        try:
            return self._web3_client.get_token_balance(address, token_address)
        except Exception as e:
            logger.error("Failed to get token balance: %s", e)
            raise

    async def _create_erc20_transfer(
        self, from_address: str, to_address: str, token_address: str, amount: int
    ) -> dict[str, Any]:
        """Create ERC-20 transfer transaction data"""
        method_signature = "0xa9059cbb"
        padded_to_address = to_address[2:].zfill(64)
        padded_amount = hex(amount)[2:].zfill(64)
        data = method_signature + padded_to_address + padded_amount
        return {"from": from_address, "to": token_address, "data": f"0x{data}"}

    async def _create_erc20_transfer_call_data(self, to_address: str, token_address: str, amount: int) -> dict[str, Any]:
        """Create ERC-20 transfer call data for gas estimation"""
        method_signature = "0xa9059cbb"
        padded_to_address = to_address[2:].zfill(64)
        padded_amount = hex(amount)[2:].zfill(64)
        data = method_signature + padded_to_address + padded_amount
        return {"from": "0x0000000000000000000000000000000000000000", "to": token_address, "data": f"0x{data}"}

    async def _get_gas_price(self) -> int:
        """Get current gas price"""
        try:
            return self._web3_client.get_gas_price()
        except Exception as e:
            logger.error("Failed to get gas price: %s", e)
            raise

    async def _get_gas_price_gwei(self) -> Decimal:
        """Get current gas price in Gwei"""
        try:
            return self._web3_client.get_gas_price_gwei()
        except Exception as e:
            logger.error("Failed to get gas price in Gwei: %s", e)
            raise

    async def _get_nonce(self, address: str) -> int:
        """Get transaction nonce for address"""
        try:
            return self._web3_client.get_nonce(address)
        except Exception as e:
            logger.error("Failed to get nonce: %s", e)
            raise

    async def _sign_transaction(self, transaction_data: dict[str, Any], private_key: str) -> str:
        """Sign transaction with the provided private key."""
        try:
            from eth_account import Account

            if private_key.startswith("0x"):
                private_key = private_key[2:]
            account = Account.from_key(private_key)
            nonce = transaction_data.get("nonce", 0)
            gas_price = transaction_data.get("gasPrice", 0)
            gas = transaction_data.get("gas", 0)
            value = transaction_data.get("value", "0x0")
            tx_dict = {
                "nonce": int(nonce, 16) if isinstance(nonce, str) else int(nonce),
                "gasPrice": int(gas_price, 16) if isinstance(gas_price, str) else int(gas_price),
                "gas": int(gas, 16) if isinstance(gas, str) else int(gas),
                "to": transaction_data.get("to"),
                "value": int(value, 16) if isinstance(value, str) else int(value),
                "data": transaction_data.get("data", "0x"),
                "chainId": transaction_data.get("chainId", 1),
            }
            signed_tx = account.sign_transaction(tx_dict)
            return signed_tx.raw_transaction.hex()  # type: ignore[no-any-return]
        except ImportError:
            raise ImportError(
                "eth-account is required for transaction signing. Install with: pip install eth-account"
            ) from None
        except Exception as e:
            logger.error("Failed to sign transaction: %s", e)
            raise

    async def _send_raw_transaction(self, signed_transaction: str) -> str:
        """Send raw transaction"""
        try:
            return self._web3_client.send_raw_transaction(signed_transaction)
        except Exception as e:
            logger.error("Failed to send raw transaction: %s", e)
            raise

    async def _get_transaction_receipt(self, tx_hash: str) -> dict[str, Any] | None:
        """Get transaction receipt"""
        try:
            return self._web3_client.get_transaction_receipt(tx_hash)
        except Exception as e:
            logger.error("Failed to get transaction receipt: %s", e)
            raise

    async def _get_transaction_by_hash(self, tx_hash: str) -> dict[str, Any]:
        """Get transaction by hash"""
        try:
            return self._web3_client.get_transaction_by_hash(tx_hash)
        except Exception as e:
            logger.error("Failed to get transaction by hash: %s", e)
            raise

    async def _estimate_gas_call(self, call_data: dict[str, Any]) -> str:
        """Estimate gas for call"""
        try:
            gas_estimate = self._web3_client.estimate_gas(call_data)
            return hex(gas_estimate)
        except Exception as e:
            logger.error("Failed to estimate gas: %s", e)
            raise

    async def _get_wallet_transactions(
        self, address: str, limit: int, offset: int, from_block: int | None, to_block: int | None
    ) -> list[dict[str, Any]]:
        """Get wallet transactions"""
        try:
            # The scan walks up to 1000 blocks with a sync RPC call each —
            # run it off the event loop (#3106).
            return await asyncio.to_thread(self._web3_client.get_wallet_transactions, address, limit)
        except Exception as e:
            logger.error("Failed to get wallet transactions: %s", e)
            raise

    async def _sign_hash(self, message_hash: str, private_key: str) -> str:
        """Sign a hash with private key"""
        try:
            from eth_account import Account

            hash_bytes = bytes.fromhex(message_hash.removeprefix("0x"))
            account = Account.from_key(private_key)
            signed = account.unsafe_sign_hash(hash_bytes)
            return str(signed.signature.hex())
        except Exception as e:
            logger.error("Failed to sign hash: %s", e)
            raise

    async def _verify_signature(self, message_hash: str, signature: str, address: str) -> bool:
        """Verify a signature by recovering the signer's address from the hash."""
        try:
            from eth_account import Account

            hash_bytes = bytes.fromhex(message_hash.removeprefix("0x"))
            sig_bytes = bytes.fromhex(signature.removeprefix("0x"))
            recovered = Account._recover_hash(hash_bytes, signature=sig_bytes)
            return str(recovered).lower() == address.lower()
        except _ops_error_types() as e:
            logger.error("Failed to verify signature: %s", e)
            return False


class PolygonWalletAdapter(EthereumWalletAdapter):
    """Polygon wallet adapter (inherits from Ethereum with chain-specific settings)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(137, rpc_url, security_level)
        self.chain_id = 137


class BSCWalletAdapter(EthereumWalletAdapter):
    """BSC wallet adapter (inherits from Ethereum with chain-specific settings)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(56, rpc_url, security_level)
        self.chain_id = 56


class ArbitrumWalletAdapter(EthereumWalletAdapter):
    """Arbitrum wallet adapter (inherits from Ethereum with chain-specific settings)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(42161, rpc_url, security_level)
        self.chain_id = 42161


class OptimismWalletAdapter(EthereumWalletAdapter):
    """Optimism wallet adapter (inherits from Ethereum with chain-specific settings)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(10, rpc_url, security_level)
        self.chain_id = 10


class AvalancheWalletAdapter(EthereumWalletAdapter):
    """Avalanche wallet adapter (inherits from Ethereum with chain-specific settings)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(43114, rpc_url, security_level)
        self.chain_id = 43114


class AITBCWalletAdapter(EnhancedWalletAdapter):
    """Native wallet adapter using the AITBC RPC protocol (not Ethereum-compatible)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM, chain_id: int = 1000):
        super().__init__(chain_id, ChainType.AITBC, rpc_url, security_level)
        self.chain_id = chain_id
        # Use environment variable for actual chain ID string
        self.aitbc_chain_id = os.getenv("CHAIN_ID", "")
        self._http_client = AITBCHTTPClient(base_url=rpc_url, timeout=30)

    def _chain_params(self) -> dict[str, str]:
        """Query params carrying the chain id when one is configured."""
        return {"chain_id": self.aitbc_chain_id} if self.aitbc_chain_id else {}

    async def create_wallet(self, owner_address: str, security_config: dict[str, Any]) -> dict[str, Any]:
        """Create a new wallet with enhanced security"""
        try:
            from eth_account import Account

            account = Account.create()
            address = account.address
            wallet_data = {
                "address": address,
                "chain_id": self.chain_id,
                "chain_type": self.chain_type.value,
                "aitbc_chain_id": self.aitbc_chain_id,
                "owner_address": owner_address,
                "security_level": self.security_level.value,
                "created_at": datetime.now(UTC).isoformat(),
                "status": WalletStatus.ACTIVE.value,
                "nonce": 0,
                "transaction_count": 0,
            }
            logger.info("Created %s wallet %s for owner %s", _brand.wallet_name, address, owner_address)
            return wallet_data
        except Exception as e:
            logger.error("Error creating %s wallet: %s", _brand.wallet_name, e)
            raise

    async def get_balance(self, wallet_address: str, token_address: str | None = None) -> dict[str, Any]:
        """Get wallet balance using AITBC RPC"""
        try:
            if not await self.validate_address(wallet_address):
                raise ValueError(f"Invalid AITBC address: {wallet_address}")
            try:
                response = self._http_client.get(f"rpc/account/{wallet_address}", params=self._chain_params())
            except NetworkError as e:
                cause = getattr(e, "__cause__", None)
                # An address that has never transacted has no chain account yet.
                if getattr(getattr(cause, "response", None), "status_code", None) != 404:
                    raise
                response = {}
            balance = response.get("balance", 0)
            nonce = response.get("nonce", 0)
            return {
                "address": wallet_address,
                "chain_id": self.chain_id,
                "aitbc_chain_id": self.aitbc_chain_id,
                "balance": balance,
                "nonce": nonce,
                "token_balances": {},
                "last_updated": datetime.now(UTC).isoformat(),
            }
        except Exception as e:
            logger.error("Error getting balance for %s: %s", wallet_address, e)
            raise

    async def execute_transaction(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
        gas_limit: int | None = None,
        gas_price: int | None = None,
        private_key: str | None = None,
    ) -> dict[str, Any]:
        """Execute an AITBC transaction using native RPC"""
        try:
            if not await self.validate_address(from_address) or not await self.validate_address(to_address):
                raise ValueError("Invalid addresses provided")
            amount_dec = validate_positive_amount(amount)
            if amount_dec != amount_dec.to_integral_value():
                raise ValueError("AITBC amount must be a whole number of atomic units")
            amount_int = int(amount_dec)
            # TransactionRequest's before-validator injects "to"/"amount" into
            # payload before signature verification, so the signed body must
            # already contain them or the canonical JSON won't match.
            payload = dict(data.get("payload") or {}) if data else {}
            payload.setdefault("to", to_address)
            payload.setdefault("amount", amount_int)
            nonce = await self._get_nonce(from_address)
            if nonce is None:
                # #3075: definite pre-send failure — ValueError lets the
                # caller release the spend claim; nothing was signed.
                raise ValueError("Account nonce unavailable — refusing to sign at a fabricated nonce")
            # #4436: the confirmed nonce alone reuses the slot of a still-
            # pending earlier send — the node refuses the duplicate and the
            # manager (pre-fix) burned the spend claim on it. Sign past the
            # sender's pending nonces; an unclassifiable view refuses.
            nonce = await self._pending_aware_nonce(from_address, nonce)
            transaction_data = {
                "from": from_address,
                "to": to_address,
                "amount": amount_int,
                "fee": gas_price or 36,
                "nonce": nonce,
                "payload": payload,
                "type": (data or {}).get("type", "TRANSFER"),
                "chain_id": (data or {}).get("chain_id") or self.aitbc_chain_id,
            }
            signature = data.get("signature", "") if data else ""
            if not signature:
                if not private_key:
                    raise ValueError("Private key is required to sign the transaction")
                signature = sign_transaction_data(transaction_data, private_key)
            transaction_data["signature"] = signature
            response = self._http_client.post("rpc/transaction", json=transaction_data)
            tx_hash = response.get("transaction_hash")
            if not tx_hash:
                # #4436: a 2xx without a hash is the ambiguous class — the
                # node may still have mempool-accepted the tx. Keep the
                # spend claim for reconcile, never record a confirmed
                # consume with an empty hash.
                raise AmbiguousRequestError("transaction submit returned no transaction_hash")
            result = {
                "transaction_hash": tx_hash,
                "from": from_address,
                "to": to_address,
                "amount": str(amount),
                "fee": transaction_data["fee"],
                "nonce": transaction_data["nonce"],
                "status": TransactionStatus.PENDING.value,
                "created_at": datetime.now(UTC).isoformat(),
            }
            logger.info("Executed AITBC transaction %s", result["transaction_hash"])
            return result
        except Exception as e:
            logger.error("Error executing AITBC transaction: %s", e)
            raise

    async def get_transaction_status(self, transaction_hash: str) -> dict[str, Any]:
        """Get transaction status using AITBC RPC"""
        try:
            tx = self._http_client.get(f"rpc/transaction/{transaction_hash}", params=self._chain_params())
        except NetworkError as e:
            cause = getattr(e, "__cause__", None)
            if getattr(getattr(cause, "response", None), "status_code", None) == 404:
                return {"transaction_hash": transaction_hash, "status": "not_found", "found": False}
            logger.error("Error getting transaction status: %s", e)
            raise
        except Exception as e:
            logger.error("Error getting transaction status: %s", e)
            raise
        return {
            "transaction_hash": transaction_hash,
            "status": tx.get("status", "unknown"),
            "from": tx.get("from", ""),
            "to": tx.get("to", ""),
            "amount": str(tx.get("amount", 0)),
            "fee": tx.get("fee", 0),
            "block_height": tx.get("block_height"),
            "found": True,
        }

    async def estimate_gas(
        self,
        from_address: str,
        to_address: str,
        amount: Decimal | int | str,
        token_address: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Estimate transaction fee (AITBC uses fixed fees, not gas)"""
        return {"gas_limit": 0, "gas_price": 0, "estimated_fee": 36, "currency": "AIT"}

    async def validate_address(self, address: str) -> bool:
        """Validate AITBC address format (Ethereum-style 0x checksum address)"""
        try:
            if not address or not isinstance(address, str):
                return False
            if address.startswith("0x") and len(address) == 42:
                from eth_utils import is_checksum_address

                return is_checksum_address(address)
            return False
        except _ops_error_types():
            return False

    async def _get_nonce(self, address: str) -> int | None:
        """Account nonce, or ``None`` when no chain nonce truth exists (#3075).

        Only a real non-negative int counts — explicit ``0`` included (the
        #3015 genus). A missing/null/string/bool/float/negative nonce and
        any probe failure are all "no source": the old shape returned ``0``
        for every one of them, which signed envelopes at a fabricated
        nonce — doomed at admission, inside the spend-session claim window.
        """
        try:
            response = self._http_client.get(f"rpc/account/{address}", params=self._chain_params())
        except _ops_error_types() as e:
            logger.error("Error getting nonce for %s: %s", address, e)
            return None
        nonce = parse_account_nonce(response)
        if nonce is None:
            logger.warning("Account nonce response for %s carried no valid nonce", address)
        return nonce

    async def _pending_aware_nonce(self, address: str, sealed: int) -> int:
        """Lowest free nonce at or above ``sealed`` given the sender's
        pending mempool transactions (#4436).

        Mirrors the CLI's ``pending_nonce_floor``: the ``nonce_view``
        probe classifies mempool entries against sealed state so a tx the
        chain already confirmed does not hold its slot. An incomplete view
        (``nonce_view_complete`` not true — older nodes, or a node that
        could not classify) or a probe failure raises ``ValueError``: a
        definite pre-send refusal that releases the spend claim, never a
        nonce guessed across a possibly-occupied slot.
        """
        try:
            data = self._http_client.get(
                "rpc/mempool",
                # #4462: sender-scoped view — the node judges completeness
                # over this sender's pending set (#4446), so a chain-wide
                # backlog cannot force nonce_view_complete=false. Nodes
                # predating the param ignore it; incomplete still refuses.
                params={**self._chain_params(), "limit": "500", "nonce_view": "true", "sender": address},
            )
        except Exception as e:
            raise ValueError(f"pending nonce view unavailable for {address}: {e}") from e
        if not isinstance(data, dict) or data.get("nonce_view_complete") is not True:
            raise ValueError(f"pending nonce view incomplete for {address} — refusing to sign")
        occupied = {
            int(tx["nonce"])
            for tx in data.get("transactions") or []
            if isinstance(tx, dict)
            and str(tx.get("from") or tx.get("sender") or "").lower() == address.lower()
            and isinstance(tx.get("nonce"), int)
            and not isinstance(tx.get("nonce"), bool)
        }
        nonce = sealed
        while nonce in occupied:
            nonce += 1
        return nonce

    async def _encrypt_private_key(self, private_key: str, security_config: dict[str, Any]) -> str:
        try:
            password = security_config.get("password")
            if not password or password in ("", "default_password"):
                raise ValueError("A non-empty, non-default encryption password is required")
            return encrypt_private_key(private_key, password)
        except Exception as e:
            logger.error("Error encrypting private key: %s", e)
            raise

    async def _get_gas_price(self) -> int:
        return 0

    async def _derive_address_from_private_key(self, private_key: str) -> str:
        try:
            from eth_account import Account

            account = Account.from_key(private_key)
            return cast(str, account.address)
        except Exception as e:
            logger.error("Error deriving address: %s", e)
            raise

    async def _sign_hash(self, message_hash: str, private_key: str) -> str:
        try:
            from eth_account import Account

            hash_bytes = bytes.fromhex(message_hash.removeprefix("0x"))
            account = Account.from_key(private_key)
            signed = account.unsafe_sign_hash(hash_bytes)
            return str(signed.signature.hex())
        except Exception as e:
            logger.error("Failed to sign hash: %s", e)
            raise

    async def _verify_signature(self, message_hash: str, signature: str, address: str) -> bool:
        try:
            from eth_account import Account

            hash_bytes = bytes.fromhex(message_hash.removeprefix("0x"))
            sig_bytes = bytes.fromhex(signature.removeprefix("0x"))
            recovered = Account._recover_hash(hash_bytes, signature=sig_bytes)
            return str(recovered).lower() == address.lower()
        except _ops_error_types() as e:
            logger.error("Failed to verify signature: %s", e)
            return False

    async def get_transaction_history(
        self,
        wallet_address: str,
        limit: int = 100,
        offset: int = 0,
        from_block: int | None = None,
        to_block: int | None = None,
    ) -> list[dict[str, Any]]:
        try:
            # /rpc/transactions returns a bare list, so ask for the honest union.
            response = self._http_client.get_json(
                "rpc/transactions", params={"address": wallet_address, "limit": limit, **self._chain_params()}
            )
            transactions = response if isinstance(response, list) else response.get("transactions", [])
            formatted = []
            for tx in transactions:
                formatted.append(
                    {
                        "hash": tx.get("hash", ""),
                        "from": tx.get("from", ""),
                        "to": tx.get("to", ""),
                        "value": str(tx.get("amount", 0)),
                        "block_number": tx.get("block_height"),
                        "timestamp": tx.get("timestamp"),
                        "fee": tx.get("fee", 0),
                        "status": tx.get("status", "unknown"),
                    }
                )
            return formatted
        except Exception as e:
            logger.error("Error getting transaction history: %s", e)
            raise


class AITBCMainnetWalletAdapter(AITBCWalletAdapter):
    """AITBC mainnet wallet adapter (chain_id=1000)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(rpc_url, security_level, chain_id=1000)


class AITBCTestnetWalletAdapter(AITBCWalletAdapter):
    """AITBC testnet wallet adapter (chain_id=1001)"""

    def __init__(self, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM):
        super().__init__(rpc_url, security_level, chain_id=1001)


# Process-wide adapter cache (#3855 MEM-HTTP-CLIENT-CHURN-1): coordinator-api
# built a fresh EnhancedWalletAdapter per request — each carrying a Web3Client
# (whose constructor performs a blocking ``is_connected()`` RPC) or an
# AITBCHTTPClient session. Adapters hold only config (chain_id, rpc_url,
# security_level) plus their transport clients, which are now pooled
# process-wide themselves, so one adapter per config is safe to share.
_shared_adapters: dict[tuple[int, str, SecurityLevel], EnhancedWalletAdapter] = {}
_shared_adapters_lock = threading.Lock()


class WalletAdapterFactory:
    """Factory for creating wallet adapters for different chains"""

    @staticmethod
    def create_adapter(
        chain_id: int, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM
    ) -> EnhancedWalletAdapter:
        """Create wallet adapter for specified chain"""
        chain_adapters = {
            1: EthereumWalletAdapter,
            137: PolygonWalletAdapter,
            56: BSCWalletAdapter,
            42161: ArbitrumWalletAdapter,
            10: OptimismWalletAdapter,
            43114: AvalancheWalletAdapter,
            1000: AITBCMainnetWalletAdapter,
            1001: AITBCTestnetWalletAdapter,
        }
        adapter_class = chain_adapters.get(chain_id)
        if not adapter_class:
            raise ValueError(f"Unsupported chain ID: {chain_id}")
        # AITBC adapters take rpc_url first; EVM adapters take chain_id first.
        if chain_id in (1000, 1001):
            return adapter_class(rpc_url, security_level)  # type: ignore[no-any-return]
        return adapter_class(chain_id, rpc_url, security_level)  # type: ignore[no-any-return]

    @staticmethod
    def get_shared_adapter(
        chain_id: int, rpc_url: str, security_level: SecurityLevel = SecurityLevel.MEDIUM
    ) -> EnhancedWalletAdapter:
        """Process-wide adapter for a chain config (#3855).

        Same construction as :meth:`create_adapter`, but cached per
        ``(chain_id, rpc_url, security_level)`` so per-request callers stop
        rebuilding transports. Use this for stateless call paths; keep
        ``create_adapter`` when a caller needs a guaranteed-fresh instance.
        """
        level = SecurityLevel(security_level)
        key = (chain_id, rpc_url, level)
        adapter = _shared_adapters.get(key)
        if adapter is None:
            with _shared_adapters_lock:
                adapter = _shared_adapters.get(key)
                if adapter is None:
                    adapter = WalletAdapterFactory.create_adapter(chain_id, rpc_url, level)
                    _shared_adapters[key] = adapter
        return adapter

    @staticmethod
    def reset_shared_adapters() -> None:
        """Drop all cached adapters (tests only)."""
        with _shared_adapters_lock:
            _shared_adapters.clear()

    @staticmethod
    def get_supported_chains() -> list[int]:
        """Get list of supported chain IDs"""
        return [1, 137, 56, 42161, 10, 43114, 1000, 1001]

    @staticmethod
    def get_chain_info(chain_id: int) -> dict[str, Any]:
        """Get chain information"""
        chain_info = {
            1: {"name": "Ethereum", "symbol": "ETH", "decimals": 18},
            137: {"name": "Polygon", "symbol": "MATIC", "decimals": 18},
            56: {"name": "BSC", "symbol": "BNB", "decimals": 18},
            42161: {"name": "Arbitrum", "symbol": "ETH", "decimals": 18},
            10: {"name": "Optimism", "symbol": "ETH", "decimals": 18},
            43114: {"name": "Avalanche", "symbol": "AVAX", "decimals": 18},
            1000: {"name": "AITBC Mainnet", "symbol": "AIT", "decimals": 0},
            1001: {"name": "AITBC Testnet", "symbol": "AIT", "decimals": 0},
        }
        return chain_info.get(chain_id, {"name": "Unknown", "symbol": "???", "decimals": 18})
