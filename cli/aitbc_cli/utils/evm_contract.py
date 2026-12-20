"""CLI EVM contract client for protected GPU rentals.

Wraps ``aitbc.ethereum_rpc.EthereumRPCClient`` with the helpers needed by
the ``aitbc market gpu`` commands: building, signing, and submitting
``AIPowerRental`` and ``EscrowService`` calls using a buyer's file-wallet
private key, then polling and validating the receipt.

The client is intentionally thin -- it does not manage gas pricing
strategies or nonces beyond the minimum needed for a protected rental --
so the command layer retains full control over what is signed.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient


# Minimal ABI fragments for the calls the CLI needs. The full ABIs live in
# the contracts package; these are kept inline so the CLI does not depend on
# the Solidity toolchain at runtime.
_AIPOWER_RENTAL_ABI: list[dict[str, Any]] = [
    {
        "inputs": [
            {"name": "_agreementId", "type": "uint256"},
        ],
        "name": "startRental",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "getRentalAgreement",
        # Flat outputs, not a single tuple: the deployed contract's struct
        # contains a dynamic member (gpuModel string), and the chain returns
        # the struct head inline without the outer tuple offset that
        # eth_abi/web3 tuple decoding expects — a tuple-typed output dies
        # with BadFunctionCallOutput on real return data (#2756 respin).
        # The 12 fields and their order are identical either way; callers
        # index positionally (1=provider, 2=consumer, 4=price, 7=platformFee).
        "outputs": [
            {"name": "agreementId", "type": "uint256"},
            {"name": "provider", "type": "address"},
            {"name": "consumer", "type": "address"},
            {"name": "duration", "type": "uint256"},
            {"name": "price", "type": "uint256"},
            {"name": "startTime", "type": "uint256"},
            {"name": "endTime", "type": "uint256"},
            {"name": "platformFee", "type": "uint256"},
            {"name": "status", "type": "uint8"},
            # No `performance` field: getRentalAgreement returns 12 values;
            # PerformanceMetrics was split to getRentalPerformance
            # (adf9d808b stack-too-deep fix). Metrics come via
            # getRentalPerformance, not this call.
            {"name": "gpuModel", "type": "string"},
            {"name": "computeUnits", "type": "uint256"},
            {"name": "performanceProof", "type": "bytes32"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "_provider", "type": "address"},
            {"name": "_consumer", "type": "address"},
            {"name": "_duration", "type": "uint256"},
            {"name": "_price", "type": "uint256"},
            {"name": "_gpuModel", "type": "string"},
            {"name": "_computeUnits", "type": "uint256"},
        ],
        "name": "createRental",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "_provider", "type": "address"},
            {"name": "_consumer", "type": "address"},
            {"name": "_resourceId", "type": "string"},
            {"name": "_modelId", "type": "string"},
            {"name": "_gpuCount", "type": "uint256"},
            {"name": "_duration", "type": "uint256"},
            {"name": "_price", "type": "uint256"},
            {"name": "_buyerMaxTotal", "type": "uint256"},
            {"name": "_settlementUnitScale", "type": "uint256"},
            # #3070: digest of the signed energy quote the agreement funds —
            # required non-zero so every protected agreement binds one quote.
            {"name": "_quoteDigest", "type": "bytes32"},
        ],
        "name": "createProtectedRental",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "providerAccepted",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "agreementQuoteDigest",
        "outputs": [{"name": "", "type": "bytes32"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "agreementCounter",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "requireProtectedRentals",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "paused",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "", "type": "address"}],
        "name": "authorizedConsumers",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "", "type": "address"}],
        "name": "authorizedProviders",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "minRentalDuration",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "maxRentalDuration",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "completeRental",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"name": "_agreementId", "type": "uint256"},
            {"name": "_reason", "type": "string"},
        ],
        "name": "disputeRental",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "cancelRental",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "_agreementId", "type": "uint256"}],
        "name": "getDisputeInfo",
        # DisputeInfo struct: (exists, initiator, reason, disputeTime,
        # resolved, resolutionAmount). Unlike getRentalAgreement — whose
        # contract function returns 12 flat values — this function really
        # returns a struct, so the tuple output is the correct ABI shape
        # and web3 decodes it to an AttributeDict (#2756 was the flat case).
        "outputs": [
            {
                "name": "",
                "type": "tuple",
                "components": [
                    {"name": "exists", "type": "bool"},
                    {"name": "initiator", "type": "address"},
                    {"name": "reason", "type": "string"},
                    {"name": "disputeTime", "type": "uint256"},
                    {"name": "resolved", "type": "bool"},
                    {"name": "resolutionAmount", "type": "uint256"},
                ],
            }
        ],
        "stateMutability": "view",
        "type": "function",
    },
]

_ERC20_ABI: list[dict[str, Any]] = [
    {
        "inputs": [
            {"name": "spender", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "approve",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [{"name": "owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "stateMutability": "view",
        "type": "function",
    },
]


@dataclass
class EVMTransactionResult:
    """Result of a submitted EVM transaction."""

    tx_hash: str
    status: int  # 1 = success, 0 = failure
    block_number: int
    gas_used: int
    from_address: str
    to_address: str


class EVMContractClient:
    """Thin EVM contract client for CLI protected-rental operations."""

    def __init__(
        self,
        rpc_url: str,
        chain_id: int,
        rental_contract_address: str,
        token_contract_address: str,
    ) -> None:
        self.rpc = EthereumRPCClient(EthereumConfig(rpc_url=rpc_url, network=str(chain_id)))
        self.chain_id = chain_id
        self.rental_contract = rental_contract_address
        self.token_contract = token_contract_address

    def get_rental_agreement(self, agreement_id: int) -> list[Any]:
        """Read a rental agreement from the AIPowerRental contract."""
        result = self.rpc.call_contract(
            contract_address=self.rental_contract,
            abi=_AIPOWER_RENTAL_ABI,
            function_name="getRentalAgreement",
            args=[agreement_id],
        )
        return list(result)

    def get_token_balance(self, address: str) -> int:
        """Read the ERC-20 balance of ``address``."""
        result = self.rpc.call_contract(
            contract_address=self.token_contract,
            abi=_ERC20_ABI,
            function_name="balanceOf",
            args=[address],
        )
        return int(result)

    def get_token_decimals(self) -> int:
        """Read the ERC-20 decimals."""
        result = self.rpc.call_contract(
            contract_address=self.token_contract,
            abi=_ERC20_ABI,
            function_name="decimals",
            args=[],
        )
        return int(result)

    def _rental_view(self, function_name: str, args: list[Any] | None = None) -> Any:
        """eth_call a view function on AIPowerRental."""
        return self.rpc.call_contract(
            contract_address=self.rental_contract,
            abi=_AIPOWER_RENTAL_ABI,
            function_name=function_name,
            args=args or [],
        )

    def get_dispute_info(self, agreement_id: int) -> Any:
        """Read the DisputeInfo struct for an agreement (exists/resolved/...)."""
        return self._rental_view("getDisputeInfo", [agreement_id])

    def agreement_counter(self) -> int:
        """Next agreement id the contract will mint (agreementCounter)."""
        return int(self._rental_view("agreementCounter"))

    def require_protected_rentals(self) -> bool:
        """Whether legacy createRental is disabled on-chain."""
        return bool(self._rental_view("requireProtectedRentals"))

    def rentals_paused(self) -> bool:
        """Whether the contract is paused."""
        return bool(self._rental_view("paused"))

    def is_authorized_consumer(self, address: str) -> bool:
        """Whether ``address`` may call createRental/createProtectedRental."""
        return bool(self._rental_view("authorizedConsumers", [address]))

    def is_authorized_provider(self, address: str) -> bool:
        """Whether ``address`` is an authorized rental provider."""
        return bool(self._rental_view("authorizedProviders", [address]))

    def provider_accepted(self, agreement_id: int) -> bool:
        """Whether the agreement's provider consented (#3070)."""
        return bool(self._rental_view("providerAccepted", [agreement_id]))

    def agreement_quote_digest(self, agreement_id: int) -> str:
        """The energy-quote digest the agreement was created against (#4392).

        ``createProtectedRental`` records ``_quoteDigest`` on-chain; the
        coordinator's funding path requires it to equal the presented
        quote's ``digest_sha256()``, so the CLI checks it before approving
        funds — an agreement bound to a different quote must never be
        funded by this buyer.
        """
        return str(self._rental_view("agreementQuoteDigest", [agreement_id]))

    def rental_duration_bounds(self) -> tuple[int, int]:
        """(minRentalDuration, maxRentalDuration) in seconds."""
        return int(self._rental_view("minRentalDuration")), int(self._rental_view("maxRentalDuration"))

    def _gas_limit(
        self,
        function_name: str,
        estimate_tx: dict[str, Any],
        gas_limit: int | None,
    ) -> int:
        """Resolve the gas limit for a transaction.

        An explicit ``gas_limit`` is used verbatim; otherwise the limit is
        ``eth_estimateGas`` plus 25% headroom. Estimate failures raise
        ``RuntimeError`` -- no silent fallback to stale hardcoded values.
        """
        if gas_limit is not None:
            return gas_limit
        try:
            estimate = self.rpc.estimate_gas(estimate_tx)
        except Exception as e:
            raise RuntimeError(f"eth_estimateGas failed for {function_name}: {e}") from e
        return math.ceil(estimate * 5 / 4)

    def build_approve_tx(
        self,
        spender: str,
        amount: int,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an ERC-20 approve transaction dict for external signing."""
        if gas_price is None:
            gas_price = int(self.rpc.get_gas_price()["wei"])
        data = self.rpc.encode_function_call(
            abi=_ERC20_ABI,
            function_name="approve",
            args=[spender, amount],
        )
        return {
            "to": self.token_contract,
            "from": from_address,
            "nonce": nonce,
            "gas": self._gas_limit(
                "approve",
                {"from": from_address, "to": self.token_contract, "data": data, "value": 0},
                gas_limit,
            ),
            "gasPrice": gas_price,
            "chainId": self.chain_id,
            "data": data,
            "value": 0,
        }

    def build_start_rental_tx(
        self,
        agreement_id: int,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an AIPowerRental.startRental transaction dict for external signing."""
        if gas_price is None:
            gas_price = int(self.rpc.get_gas_price()["wei"])
        data = self.rpc.encode_function_call(
            abi=_AIPOWER_RENTAL_ABI,
            function_name="startRental",
            args=[agreement_id],
        )
        return {
            "to": self.rental_contract,
            "from": from_address,
            "nonce": nonce,
            "gas": self._gas_limit(
                "startRental",
                {"from": from_address, "to": self.rental_contract, "data": data, "value": 0},
                gas_limit,
            ),
            "gasPrice": gas_price,
            "chainId": self.chain_id,
            "data": data,
            "value": 0,
        }

    def build_create_rental_tx(
        self,
        provider: str,
        consumer: str,
        duration: int,
        price_units: int,
        gpu_model: str,
        compute_units: int,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an AIPowerRental.createRental transaction dict for external signing."""
        if gas_price is None:
            gas_price = int(self.rpc.get_gas_price()["wei"])
        data = self.rpc.encode_function_call(
            abi=_AIPOWER_RENTAL_ABI,
            function_name="createRental",
            args=[provider, consumer, duration, price_units, gpu_model, compute_units],
        )
        return {
            "to": self.rental_contract,
            "from": from_address,
            "nonce": nonce,
            "gas": self._gas_limit(
                "createRental",
                {"from": from_address, "to": self.rental_contract, "data": data, "value": 0},
                gas_limit,
            ),
            "gasPrice": gas_price,
            "chainId": self.chain_id,
            "data": data,
            "value": 0,
        }

    def build_complete_rental_tx(
        self,
        agreement_id: int,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an AIPowerRental.completeRental transaction dict."""
        if gas_price is None:
            gas_price = int(self.rpc.get_gas_price()["wei"])
        data = self.rpc.encode_function_call(
            abi=_AIPOWER_RENTAL_ABI,
            function_name="completeRental",
            args=[agreement_id],
        )
        return {
            "to": self.rental_contract,
            "from": from_address,
            "nonce": nonce,
            "gas": self._gas_limit(
                "completeRental",
                {"from": from_address, "to": self.rental_contract, "data": data, "value": 0},
                gas_limit,
            ),
            "gasPrice": gas_price,
            "chainId": self.chain_id,
            "data": data,
            "value": 0,
        }

    def _build_agreement_tx(
        self,
        function_name: str,
        args: list[Any],
        from_address: str,
        nonce: int,
        gas_limit: int | None,
        gas_price: int | None,
    ) -> dict[str, Any]:
        """Shared builder for the participant settlement calls."""
        if gas_price is None:
            gas_price = int(self.rpc.get_gas_price()["wei"])
        data = self.rpc.encode_function_call(
            abi=_AIPOWER_RENTAL_ABI,
            function_name=function_name,
            args=args,
        )
        return {
            "to": self.rental_contract,
            "from": from_address,
            "nonce": nonce,
            "gas": self._gas_limit(
                function_name,
                {"from": from_address, "to": self.rental_contract, "data": data, "value": 0},
                gas_limit,
            ),
            "gasPrice": gas_price,
            "chainId": self.chain_id,
            "data": data,
            "value": 0,
        }

    def build_dispute_rental_tx(
        self,
        agreement_id: int,
        reason: str,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an AIPowerRental.disputeRental transaction dict (participant only)."""
        return self._build_agreement_tx("disputeRental", [agreement_id, reason], from_address, nonce, gas_limit, gas_price)

    def build_cancel_rental_tx(
        self,
        agreement_id: int,
        from_address: str,
        nonce: int,
        gas_limit: int | None = None,
        gas_price: int | None = None,
    ) -> dict[str, Any]:
        """Build an AIPowerRental.cancelRental transaction dict (Created status only)."""
        return self._build_agreement_tx("cancelRental", [agreement_id], from_address, nonce, gas_limit, gas_price)

    def sign_transaction(self, tx: dict[str, Any], private_key: str) -> str:
        """Sign an EVM transaction and return the raw hex string."""
        return self.rpc.sign_transaction(tx, private_key)

    def send_raw_transaction(self, raw_tx_hex: str) -> str:
        """Submit a raw signed transaction and return the tx hash."""
        return self.rpc.send_raw_transaction(raw_tx_hex)

    def wait_for_receipt(
        self,
        tx_hash: str,
        timeout_seconds: int = 120,
        poll_interval: float = 2.0,
    ) -> EVMTransactionResult:
        """Poll for a transaction receipt and return a structured result.

        Raises ``TimeoutError`` if the transaction is not mined within
        ``timeout_seconds``.
        """
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            receipt = self.rpc.get_transaction_receipt(tx_hash)
            if receipt is not None:
                # EthereumRPCClient.get_transaction_receipt returns the
                # normalized snake_case dict — reading camelCase keys here
                # reported block_number 0 / gas_used 0 / from "" for every
                # mined tx (#4929).
                return EVMTransactionResult(
                    tx_hash=tx_hash,
                    status=int(receipt.get("status", 0)),
                    block_number=int(receipt.get("block_number", 0)),
                    gas_used=int(receipt.get("gas_used", 0)),
                    from_address=(receipt.get("from") or "").lower(),
                    to_address=(receipt.get("to") or "").lower(),
                )
            time.sleep(poll_interval)
        raise TimeoutError(f"Transaction {tx_hash} not mined within {timeout_seconds}s")

    def submit_and_wait(
        self,
        tx: dict[str, Any],
        private_key: str,
        timeout_seconds: int = 120,
    ) -> EVMTransactionResult:
        """Sign, submit, and wait for a transaction in one call."""
        raw = self.sign_transaction(tx, private_key)
        tx_hash = self.send_raw_transaction(raw)
        return self.wait_for_receipt(tx_hash, timeout_seconds=timeout_seconds)
