"""Chain-aware blockchain RPC client for market operations (v0.6.6 §A2).

Provides a thin async HTTP client wrapping the blockchain node's RPC API
with chain_id-aware methods for:
- Querying GPU offers from the blockchain (GET /rpc/gpus)
- Getting a single GPU offer by ID (GET /rpc/gpu/info/{gpu_id})
- Submitting transactions with chain_id (POST /rpc/transaction)
- Registering GPUs on-chain (POST /rpc/gpu/register)
- Allocating GPUs on-chain (POST /rpc/gpu/allocate)
- Verifying escrow status (GET /rpc/escrow/{job_id})
- Releasing escrow to the provider (POST /rpc/escrow/{job_id}/release)
- Refunding escrow to the buyer (POST /rpc/escrow/{job_id}/refund)

Uses httpx.AsyncClient directly. Retry/circuit-breaker can be layered on
top by wiring in ``aitbc.network.client.AsyncAITBCHTTPClient`` in a future
release; for v0.6.6 we keep the dependency surface minimal.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, cast

import httpx

from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import quote_path_segment

logger = logging.getLogger(__name__)


class ChainProbeInconclusiveError(RuntimeError):
    """A chain probe window was truncated or malformed, so absence is unproven."""


def _escrow_lock_tx_matches(tx: Any, job_id: str, expected_sender: str) -> bool:
    """True when one mempool entry is a sender-matched ESCROW_LOCK for job_id."""
    if not isinstance(tx, dict) or tx.get("type") != "ESCROW_LOCK":
        return False
    try:
        tx_sender = canonical_address(str(tx.get("sender") or tx.get("from") or ""))
    except (TypeError, ValueError):
        return False
    if not expected_sender or tx_sender != expected_sender:
        return False
    payload = tx.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    return bool(isinstance(payload, dict) and payload.get("job_id") == job_id)


def _require_pre_eviction_mempool_window_complete(data: dict[str, Any], limit: int) -> None:
    """Fail closed unless the node proves the pre-eviction window complete.

    Sealed entries are evicted after the node's limit slice. Post-eviction
    ``len(transactions)`` therefore cannot distinguish "short because the
    window was complete" from "full before eviction, then shrunk" — the
    latter can hide a live lock. Nodes older than the completeness metadata
    are unknown for money-proof purposes, never proven-empty.
    """
    truncated = data.get("raw_window_truncated")
    if truncated is False:
        return
    if truncated is True:
        raise ChainProbeInconclusiveError(f"mempool sender window is truncated at {limit} raw entries")
    raise ChainProbeInconclusiveError("mempool response lacks pre-eviction completeness metadata")


class BlockchainRPCClient:
    """Chain-aware blockchain RPC client for market operations.

    Wraps httpx.AsyncClient with chain_id-aware methods for offer queries,
    transaction submission, GPU registration/allocation, escrow verification,
    and escrow release/refund.
    """

    def __init__(
        self,
        rpc_url: str = "http://localhost:8202",
        timeout: float = 10.0,
        api_key: str | None = None,
        settlement_api_key: str | None = None,
    ) -> None:
        self._rpc_url = rpc_url.rstrip("/")
        self._timeout = timeout
        self._api_key = api_key or os.environ.get("BLOCKCHAIN_RPC_API_KEY")
        # Dedicated settlement credential for release/refund (#1917); falls
        # back to the node's env like the RPC key does.
        self._settlement_api_key = settlement_api_key or os.environ.get("BLOCKCHAIN_RPC_SETTLEMENT_API_KEY")

    @property
    def rpc_url(self) -> str:
        """Base RPC URL (no trailing slash)."""
        return self._rpc_url

    def _headers(self) -> dict[str, str] | None:
        """Return default request headers, including the RPC API key if configured."""
        return {"X-API-Key": self._api_key} if self._api_key else None

    def _settlement_headers(self) -> dict[str, str] | None:
        """X-Settlement-Key for escrow release/refund (#1917); None when unset —
        the node then refuses, which is the intended fail-closed behaviour."""
        return {"X-Settlement-Key": self._settlement_api_key} if self._settlement_api_key else None

    def _client(self) -> httpx.AsyncClient:
        """Return an httpx client with the configured headers."""
        return httpx.AsyncClient(timeout=self._timeout, headers=self._headers())

    async def query_offers(
        self,
        chain_id: str | None = None,
        status: str | None = None,
        gpu_model: str | None = None,
        region: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Query GPU offers from blockchain.

        Calls GET /rpc/gpus with optional chain_id and status filters.
        gpu_model and region are filtered client-side (blockchain RPC
        does not yet support them as query params).
        Returns list of offer dicts.
        """
        params: dict[str, Any] = {"limit": limit}
        if chain_id:
            params["chain_id"] = chain_id
        if status:
            params["status"] = status
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/gpus", params=params)
            resp.raise_for_status()
            data = resp.json()
        offers = data.get("gpus", data) if isinstance(data, dict) else data
        if not isinstance(offers, list):
            offers = []
        # Client-side filter for gpu_model and region
        if gpu_model:
            offers = [o for o in offers if gpu_model.lower() in str(o.get("model", "")).lower()]
        if region:
            offers = [o for o in offers if region.lower() in str(o.get("region", "")).lower()]
        return offers

    async def query_transactions(
        self,
        transaction_type: str | None = None,
        order_id: str | None = None,
        limit: int = 500,
        chain_id: str | None = None,
        job_id: str | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Query sealed transactions.

        Calls GET /rpc/transactions. ``order_id`` and ``job_id`` are matched
        server-side against the transaction payload's order_id/offer_id/bid_id
        and job_id fields respectively.
        Each returned dict includes ``tx_hash``, ``block_height``,
        ``timestamp``, and the full ``payload``.
        """
        params: dict[str, Any] = {"limit": limit}
        if transaction_type:
            params["transaction_type"] = transaction_type
        if order_id:
            params["order_id"] = order_id
        if job_id:
            params["job_id"] = job_id
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/transactions", params=params)
            resp.raise_for_status()
            data = resp.json()
        if isinstance(data, list):
            if strict and limit and len(data) >= limit:
                raise ChainProbeInconclusiveError(f"sealed transaction probe window is full at {limit} entries")
            return cast(list[dict[str, Any]], data)
        if strict:
            raise ChainProbeInconclusiveError("sealed transaction probe returned a non-list response")
        return []

    async def get_offer(self, gpu_id: str, chain_id: str | None = None) -> dict[str, Any] | None:
        """Get a single GPU offer by ID.

        Returns None if the offer is not found (404).
        """
        params: dict[str, Any] = {}
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/gpu/info/{quote_path_segment(gpu_id)}", params=params)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def get_account(self, address: str, chain_id: str | None = None) -> dict[str, Any]:
        """Get account info (balance, nonce) for an address.

        Calls GET /rpc/account/{address} with optional chain_id.
        Returns the account dict; missing account is returned as empty dict with zeros.
        """
        params: dict[str, Any] = {}
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/account/{quote_path_segment(address)}", params=params)
            if resp.status_code == 404:
                return {"balance": 0, "nonce": 0}
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def get_nonce(self, address: str, chain_id: str | None = None) -> int:
        """Get current nonce for an address."""
        account = await self.get_account(address, chain_id)
        return int(account.get("nonce", 0))

    async def get_mempool(self, chain_id: str | None = None, limit: int = 100, sender: str | None = None) -> dict[str, Any]:
        """List pending mempool transactions.

        Calls GET /rpc/mempool. Returns the node's response dict
        (``{"success": ..., "transactions": [...], "count": ...}``); each
        entry is the admitted transaction body plus response decorations,
        so ``from``/``sender``, ``nonce`` and ``payload`` are readable
        directly. Used for nonce-floor probes before signing (#3058).

        ``sender`` scopes the listing server-side (#4216) so a low-fee
        entry cannot hide behind the global fee-desc top-N. Nodes carry
        ``raw_window_truncated``/``raw_window_size`` completeness metadata
        because sealed-entry eviction happens after the limit slice; money
        probes must treat older nodes without that metadata as unknown.
        """
        params: dict[str, Any] = {"limit": limit}
        if chain_id:
            params["chain_id"] = chain_id
        if sender:
            params["sender"] = sender
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/mempool", params=params)
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, dict):
            # A non-dict 200 body is a malformed answer, not an empty pool —
            # returning {"transactions": []} would read as proven-absent
            # downstream (#4425).
            raise ValueError(f"mempool probe returned a non-dict body: {type(data).__name__}")
        return cast(dict[str, Any], data)

    async def get_chain_height(self, chain_id: str | None = None) -> int:
        """Get the current sealed chain height.

        Calls GET /rpc/height (``{"height": n}``). Raises on transport or
        shape errors — callers deciding whether an epoch is final must not
        treat a missed probe as height 0.
        """
        params: dict[str, Any] = {}
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/height", params=params)
            resp.raise_for_status()
            data = resp.json()
        height = data.get("height") if isinstance(data, dict) else None
        if not isinstance(height, int) or isinstance(height, bool) or height < 0:
            raise ValueError(f"malformed /rpc/height response: {data!r}")
        return height

    async def get_balance(self, address: str, chain_id: str | None = None) -> int:
        """Get current balance for an address."""
        account = await self.get_account(address, chain_id)
        return int(account.get("balance", 0))

    async def submit_transaction(self, tx_data: dict[str, Any]) -> dict[str, Any]:
        """Submit a transaction to the blockchain.

        The tx_data must include ``chain_id``. Calls POST /rpc/transaction.
        Returns the blockchain response dict.
        """
        if not tx_data.get("chain_id"):
            raise ValueError("tx_data must include 'chain_id'")
        async with self._client() as client:
            resp = await client.post(f"{self._rpc_url}/rpc/transaction", json=tx_data)
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def get_transaction(self, tx_hash: str, chain_id: str | None = None) -> dict[str, Any] | None:
        """Look up a transaction on the blockchain by hash.

        Calls GET /rpc/transaction/{tx_hash}. Returns None if not found (404).
        """
        params: dict[str, Any] = {}
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/transaction/{quote_path_segment(tx_hash)}", params=params)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def get_block_timestamp(self, height: int, chain_id: str | None = None) -> float | None:
        """The sealing block's consensus timestamp as a unix float, or None.

        Calls GET /rpc/block/{height}. This is the proposer-written,
        consensus-bound chain time — the only timestamp on a sealed tx that
        neither the submitter nor a rebuilding node can rewrite, which is
        why ownership proofs that compare chain time against local records
        (#5165) anchor here rather than at row or tx write times.
        """
        params: dict[str, Any] = {}
        if chain_id:
            params["chain_id"] = chain_id
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/block/{height}", params=params)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            body = resp.json() or {}
        raw = body.get("timestamp")
        if raw is None:
            return None
        if isinstance(raw, (int, float)):
            return float(raw)
        try:
            from datetime import UTC, datetime

            text = str(raw)
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            # a naive ISO string must read as UTC, not host-local — chain
            # time is UTC by consensus, and .timestamp() on a naive datetime
            # silently mis-ages by the host offset (#5165's comparison
            # inherits whatever this returns).
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.timestamp()
        except (ValueError, TypeError):
            return None

    async def verify_escrow(self, job_id: str, *, escrow_id: str | None = None) -> dict[str, Any] | None:
        """Verify escrow status on blockchain.

        Calls GET /rpc/escrow/{job_id}. Returns None if not found (404).
        For v0.6.6, escrow verification may also go through the agent-coordinator's
        escrow endpoint — this method provides direct blockchain verification.

        Args:
            job_id: The job ID used to create the escrow (path parameter on the
                blockchain RPC endpoint).
            escrow_id: Deprecated — kept for backward compatibility. If provided
                and ``job_id`` is empty, falls back to using ``escrow_id`` as the
                path parameter. New callers should pass ``job_id`` instead.
        """
        path_id = job_id or escrow_id or ""
        if not path_id:
            raise ValueError("verify_escrow requires job_id (or legacy escrow_id)")
        async with self._client() as client:
            resp = await client.get(f"{self._rpc_url}/rpc/escrow/{quote_path_segment(path_id)}")
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast(dict[str, Any] | None, resp.json())

    async def find_escrow_lock(self, job_id: str) -> dict[str, Any] | None:
        """Return the sealed ESCROW_LOCK transaction for ``job_id``, if any.

        Calls GET /rpc/transactions?transaction_type=ESCROW_LOCK&job_id=….
        The server filters on ``payload.job_id``; the payload is re-checked
        here so a loose server-side match cannot pass for this job's lock.
        Returns None when the query succeeds and finds nothing — callers
        that need "unknown, not absent" must treat a raised error separately.
        """
        async with self._client() as client:
            resp = await client.get(
                f"{self._rpc_url}/rpc/transactions",
                params={"transaction_type": "ESCROW_LOCK", "job_id": job_id, "limit": 5},
            )
            resp.raise_for_status()
            data = resp.json()
        for tx in data if isinstance(data, list) else []:
            if not isinstance(tx, dict):
                continue
            payload = tx.get("payload") or {}
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = {}
            if isinstance(payload, dict) and payload.get("job_id") == job_id:
                return cast(dict[str, Any], tx)
        return None

    async def find_pending_escrow_locks(
        self, job_id: str, buyer: str, *, limit: int = 500, chain_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return mempool-held ESCROW_LOCKs for ``job_id`` from ``buyer``.

        Mempool admission is the crash boundary of escrow create: a lock can be
        live even though no sealed transaction exists yet. The sender-scoped
        mempool window must be complete for "absent" to mean anything; a full
        window raises :class:`ChainProbeInconclusiveError` rather than failing
        open and letting a reservation expire while a lock is still in flight.
        Older nodes may ignore the server-side sender filter, so the sender is
        verified again client-side.
        """
        # The node clamps mempool pages to 500; mirror that cap locally so a
        # caller asking for more cannot make a truncated 500-row window look
        # complete merely because len(transactions) < the requested limit.
        limit = max(1, min(limit, 500))
        data = await self.get_mempool(sender=buyer, limit=limit, chain_id=chain_id)
        txs = data.get("transactions")
        if data.get("success") is False or not isinstance(txs, list):
            raise ChainProbeInconclusiveError("mempool probe returned no transaction list")
        matches: list[dict[str, Any]] = []
        try:
            expected_sender = canonical_address(buyer)
        except (TypeError, ValueError):
            expected_sender = ""
        for tx in txs:
            if _escrow_lock_tx_matches(tx, job_id, expected_sender):
                matches.append(cast(dict[str, Any], tx))
        _require_pre_eviction_mempool_window_complete(data, limit)
        return matches

    async def find_pending_escrow_lock(
        self, job_id: str, buyer: str, *, limit: int = 500, chain_id: str | None = None
    ) -> dict[str, Any] | None:
        """Return the first mempool-held ESCROW_LOCK for ``job_id`` from ``buyer``, if any."""
        matches = await self.find_pending_escrow_locks(job_id, buyer, limit=limit, chain_id=chain_id)
        return matches[0] if matches else None

    async def release_escrow(self, job_id: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Release escrow funds to the provider.

        Calls POST /rpc/escrow/{job_id}/release. Returns None if the escrow is
        not found (404). Non-404 errors are raised so the caller can decide
        whether to retry.
        """
        body = body or {}
        if not job_id:
            raise ValueError("release_escrow requires job_id")
        async with self._client() as client:
            resp = await client.post(
                f"{self._rpc_url}/rpc/escrow/{quote_path_segment(job_id)}/release",
                json=body,
                headers=self._settlement_headers(),
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def refund_escrow(self, job_id: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Refund escrow funds back to the buyer.

        Calls POST /rpc/escrow/{job_id}/refund. Returns None if the escrow is
        not found (404). Non-404 errors are raised so the caller can decide
        whether to retry.
        """
        body = body or {}
        if not job_id:
            raise ValueError("refund_escrow requires job_id")
        async with self._client() as client:
            resp = await client.post(
                f"{self._rpc_url}/rpc/escrow/{quote_path_segment(job_id)}/refund",
                json=body,
                headers=self._settlement_headers(),
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def register_gpu(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        """Submit a signed GPU_REGISTER transaction via POST /rpc/gpu/register.

        The route only accepts a signed envelope (FORK-OOB-1, issue #382); this
        client is a relay and never sees a key. Produce the envelope with the
        wallet-signed path (``aitbc gpu onchain register`` or the gpu_service
        relayer) on the host that owns the key.
        """
        async with self._client() as client:
            resp = await client.post(f"{self._rpc_url}/rpc/gpu/register", json={"tx": signed_tx})
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())

    async def allocate_gpu(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        """Submit a signed GPU_ALLOCATE transaction via POST /rpc/gpu/allocate.

        Same signed-envelope contract as :meth:`register_gpu`; the payload must
        carry ``allocation_id`` (caller-generated, e.g. ``alloc_<uuid>``).
        """
        async with self._client() as client:
            resp = await client.post(f"{self._rpc_url}/rpc/gpu/allocate", json={"tx": signed_tx})
            resp.raise_for_status()
            return cast(dict[str, Any], resp.json())
