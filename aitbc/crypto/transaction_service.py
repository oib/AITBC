"""Transaction service for generating signed coin transfer transactions.

Moved from hermes_service.services.transaction_service in v0.5.9 §1
to provide a shared implementation for both the Agent Coordinator and CLI.

Signatures are secp256k1 (Ethereum-style) and MUST stay byte-for-byte
compatible with the blockchain node's verifier
(``apps/blockchain-node/src/aitbc_chain/rpc/utils.py:verify_transaction_signature``):
the signed message is the keccak256 hash of the canonical JSON
(``sort_keys=True, separators=(",", ":")``) of the transaction fields
``{from, to, amount, fee, nonce, payload, type}`` — i.e. excluding the
``signature`` and ``chain_id`` fields (v0.5.16 §A1).
"""

import json
import os
import threading
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError
from aitbc.utils.chain_id import default_chain_id
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS
from aitbc.utils.validation import validate_address

# Transaction fields covered by the signature, in the exact shape the node
# verifier reconstructs. Keep in sync with the node verifier (see module docstring).
_SIGNED_FIELDS = ("from", "to", "amount", "fee", "nonce", "payload", "type", "chain_id")

# Expected failure surface for the RPC lookups below: AITBCError covers the
# HTTP client's NetworkError/RateLimitError/CircuitBreakerOpenError (all
# AITBCError subclasses); the builtins cover JSON/shape/parse failures.
_TX_ERRORS = (
    AITBCError,
    AttributeError,
    ImportError,
    KeyError,
    TypeError,
    ValueError,
)


def _sign_tx_errors() -> tuple[type[BaseException], ...]:
    """Exception surface for ``generate_signed_transaction``, resolved lazily.

    Signing exercises eth_keys/eth_utils, which are optional deps imported
    inside the signing path — resolving their exception types at call time
    keeps eth_keys/eth_utils/eth_hash out of this module's import graph
    (#3851). When the packages are absent the eth-specific types simply cannot
    be raised, so the builtin/AITBCError surface alone is correct.
    """
    try:
        from eth_keys.exceptions import BadSignature, ValidationError as _EthKeyValidationError

        return _TX_ERRORS + (BadSignature, _EthKeyValidationError)
    except ImportError:
        return _TX_ERRORS


def _canonical_signing_message(tx: dict[str, Any]) -> bytes:
    """Return the exact bytes that are hashed and signed for a transaction.

    Must remain identical to the node verifier's reconstruction:
    ``json.dumps(<signed fields>, sort_keys=True, separators=(",", ":"))``.
    """
    signed = {k: tx[k] for k in _SIGNED_FIELDS if k in tx}
    return json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()


class TransactionService:
    """Service for generating signed blockchain transactions."""

    def __init__(self) -> None:
        self.logger = get_logger(__name__)
        self.rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", "http://localhost:8202")
        self.chain_id = default_chain_id()
        # FAUCET_* (capped grant wallet) takes precedence; GENESIS_* is the
        # treasury fallback during the faucet key-split (#609).
        self.genesis_private_key = os.getenv("FAUCET_PRIVATE_KEY") or os.getenv("GENESIS_PRIVATE_KEY")
        self.genesis_address = os.getenv("FAUCET_ADDRESS") or os.getenv("GENESIS_ADDRESS")

    @staticmethod
    def _account_int(account_data: dict[str, Any], field: str, address: str) -> int:
        """Strict parse of an account-response integer field.

        A missing key, non-integer, boolean, or negative value means the
        probe did not return chain truth — raise instead of fabricating 0
        (#3092).
        """
        value = account_data[field]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"malformed {field} in account response for {address}: {value!r}")
        return value

    def get_nonce(self, address: str) -> int:
        """
        Get current nonce for an address from blockchain.

        Args:
            address: Wallet address

        Returns:
            Current nonce

        Raises:
            AITBCError: If the RPC probe fails
            ValueError: If the account response lacks a valid nonce
        """
        from aitbc.network import AITBCHTTPClient

        http_client = AITBCHTTPClient(base_url=self.rpc_url, timeout=5)
        account_data = http_client.get(f"/rpc/account/{address}")
        return self._account_int(account_data, "nonce", address)

    def get_balance(self, address: str) -> int:
        """
        Get current balance for an address from blockchain.

        Args:
            address: Wallet address

        Returns:
            Current balance

        Raises:
            AITBCError: If the RPC probe fails
            ValueError: If the account response lacks a valid balance
        """
        from aitbc.network import AITBCHTTPClient

        http_client = AITBCHTTPClient(base_url=self.rpc_url, timeout=5)
        account_data = http_client.get(f"/rpc/account/{address}")
        return self._account_int(account_data, "balance", address)

    def generate_signed_transaction(
        self, to_address: str, amount: int, fee: int = DEFAULT_TX_FEE_UNITS, chain_id: str | None = None
    ) -> dict[str, Any] | None:
        """
        Generate a signed blockchain transaction.

        Args:
            to_address: Recipient wallet address
            amount: Amount to transfer (in smallest unit)
            fee: Transaction fee
            chain_id: Chain identifier (defaults to self.chain_id from env)

        Returns:
            Dictionary with signed transaction or None if error
        """
        if not self.genesis_private_key:
            self.logger.error("GENESIS_PRIVATE_KEY not set - cannot sign transactions")
            return None
        if not self.genesis_address:
            self.logger.error("GENESIS_ADDRESS not set - cannot create transactions")
            return None
        try:
            from eth_keys import keys
            from eth_utils import keccak

            private_key = keys.PrivateKey(bytes.fromhex(self.genesis_private_key.removeprefix("0x")))
            signer_address = private_key.public_key.to_checksum_address()
            genesis_address = canonical_address(self.genesis_address)
            to_address = canonical_address(to_address)
            if not validate_address(genesis_address):
                self.logger.error("GENESIS_ADDRESS (%s) is not a valid 0x address", self.genesis_address)
                return None
            if not validate_address(to_address):
                self.logger.error("to_address (%s) is not a valid 0x address", to_address)
                return None
            if canonical_address(genesis_address) != canonical_address(signer_address):
                # The node recovers the signer from the signature and compares it to
                # `from`; a mismatch here guarantees a 403 rejection downstream, so we
                # fail closed rather than emit an unverifiable transaction.
                self.logger.error(
                    "GENESIS_ADDRESS (%s) does not match the secp256k1 address derived from "
                    "GENESIS_PRIVATE_KEY (%s); transactions would be rejected by the blockchain "
                    "node. Check the genesis key configuration.",
                    self.genesis_address,
                    signer_address,
                )
                return None

            actual_chain_id = chain_id if chain_id is not None else self.chain_id
            # The hub now stores and verifies EIP-55 0x addresses.  Use the canonical
            # form for the `from` field and the nonce lookup so account lookups match.
            actual_nonce = self.get_nonce(genesis_address)

            # Replicate the node's payload defaulting: for a TRANSFER posted via the
            # `from`/`to` aliases, the server injects `amount` (only) into the payload.
            transaction: dict[str, Any] = {
                "from": genesis_address,
                "to": to_address,
                "amount": amount,
                "fee": fee,
                "nonce": actual_nonce,
                "payload": {"amount": amount},
                "type": "TRANSFER",
            }

            # chain_id is part of both the POST body (for routing) and the signed
            # message (to prevent cross-chain replay). It must be set before signing.
            transaction["chain_id"] = actual_chain_id

            # Sign with secp256k1 over the canonical message (matches the node verifier).
            # eth_keys produces a 65-byte r||s||v signature with v in {0, 1}. This used to
            # note that the node's verifier expected exactly that -- which was true, and was
            # the bug (V23-01): a verifier that only accepts v in {0, 1} rejects every
            # standard Ethereum signature, which carries 27 or 28. Verification now goes
            # through aitbc.crypto.signature_recovery, which accepts either encoding, so
            # this signer is no longer coupled to the verifier's tolerance.
            signature = private_key.sign_msg_hash(keccak(_canonical_signing_message(transaction)))
            transaction["signature"] = signature.to_bytes().hex()

            self.logger.info("Generated signed transaction for %s to %s", amount, to_address)
            return transaction
        except _sign_tx_errors() as e:
            self.logger.error("Error generating signed transaction: %s", e)
            return None


# One process-wide lock serialising faucet sign→submit across the
# coordinator's two payout paths (/execute and the WS coin grant,
# #3407). Nonce selection is pending-aware (see
# FaucetTransactionService.get_nonce), but two callers that read the
# mempool in the same instant still pick the same slot — the lock makes
# the read-modify-submit sequence atomic within this process.
FAUCET_SIGNER_LOCK = threading.Lock()


class FaucetTransactionService(TransactionService):
    """FAUCET_*-only signer for the agent-coordinator faucet (#3406).

    The base class falls back ``FAUCET_*`` → ``GENESIS_*`` so treasury-keyed
    services keep working. The coordinator's grant paths must NOT inherit
    that: ``FOLLOWER_API_KEY``-reachable ``/execute`` and the WS coin grant
    would silently turn the capped faucet into a treasury-funded one the
    moment a ``FAUCET_*`` line is missing, empty or misspelled. This variant
    resolves ``FAUCET_*`` alone — an absent pair leaves the key fields empty
    and every signing path fails closed (503 upstream), with a warning so the
    misconfiguration is loud instead of silent.
    """

    def __init__(self) -> None:
        super().__init__()
        self.genesis_private_key = os.getenv("FAUCET_PRIVATE_KEY") or ""
        self.genesis_address = os.getenv("FAUCET_ADDRESS") or ""
        if not self.genesis_private_key or not self.genesis_address:
            self.logger.warning(
                "FAUCET_PRIVATE_KEY/FAUCET_ADDRESS not configured — faucet signing fails closed "
                "(GENESIS_* treasury fallback disabled for the coordinator faucet)"
            )

    def get_nonce(self, address: str) -> int:
        """Next free nonce: sealed account nonce plus occupied mempool slots.

        ``/rpc/account`` reports only confirmed nonces — a faucet payout
        still pending in the mempool does not advance it, so signing at
        the sealed value collides with the in-flight transaction and the
        node's replacement rule evicts one of them (#3407). The node's
        ``nonce_view`` mempool listing excludes durably rejected/sealed
        entries, so ``max(pending nonce) + 1`` is the next free slot.

        A probe failure or an incomplete classification degrades to the
        sealed nonce — the same convention as the escrow settlement
        nonce floor; the submit retry covers the admitted-but-unlisted
        window.
        """
        sealed = super().get_nonce(address)
        try:
            from aitbc.network import AITBCHTTPClient

            client = AITBCHTTPClient(base_url=self.rpc_url, timeout=5)
            data = client.get(
                "/rpc/mempool",
                # #4462: scope to the signing sender — completeness is then
                # judged over that sender's pending set (#4446); older
                # nodes ignore the param and answer the global view.
                params={"chain_id": self.chain_id, "limit": 500, "nonce_view": 1, "sender": address},
            )
            if not isinstance(data, dict) or data.get("nonce_view_complete") is not True:
                self.logger.warning("mempool nonce view incomplete — signing at sealed nonce %s", sealed)
                return sealed
            txs = data.get("transactions")
            if not isinstance(txs, list):
                return sealed
            pending = [
                tx["nonce"]
                for tx in txs
                if isinstance(tx, dict)
                and str(tx.get("from") or tx.get("sender") or "").lower() == address.lower()
                and isinstance(tx.get("nonce"), int)
                and not isinstance(tx.get("nonce"), bool)
            ]
            # #5136: the first free slot at or above the sealed nonce — a
            # hole before the first waiting entry (the oldest tx expired or
            # was refused) is the only slot that can land; max+1 signs above
            # it and stalls behind the hole forever.
            from .nonce_selection import first_free_nonce

            return first_free_nonce(sealed, pending)
        # probe containment: a mempool miss must not block signing
        except Exception as e:  # noqa: BLE001
            self.logger.warning("mempool nonce probe failed for %s: %s — signing at sealed nonce", address, e)
            return sealed
