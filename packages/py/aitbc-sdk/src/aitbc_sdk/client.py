"""High-level coordinator-api, wallet, and registry clients (v0.16.2 §A2)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

from aitbc_errors import NetworkError, RateLimitError
from aitbc.network import AITBCHTTPClient
from aitbc.types import GrantSummary, RegistryEntry, SDKResponse, WalletBalance

from .errors import AITBCConnectionError, AITBCRateLimitError, AITBCError


def _str(value: Any) -> str:
    """Safely coerce a response value to a string."""
    return "" if value is None else str(value)


def _decimal(value: Any) -> Decimal:
    """Safely coerce a response value to Decimal."""
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def _mapped_get(http: AITBCHTTPClient, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET through the SDK error mapping (RateLimit/Network -> SDK types)."""
    try:
        return http.get(path, params=params)
    except RateLimitError as exc:
        raise AITBCRateLimitError(str(exc)) from exc
    except NetworkError as exc:
        raise AITBCConnectionError(str(exc)) from exc


def _mapped_post(
    http: AITBCHTTPClient,
    path: str,
    json: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """POST through the SDK error mapping (RateLimit/Network -> SDK types)."""
    try:
        return http.post(path, json=json, idempotency_key=idempotency_key)
    except RateLimitError as exc:
        raise AITBCRateLimitError(str(exc)) from exc
    except NetworkError as exc:
        raise AITBCConnectionError(str(exc)) from exc


class _BaseClient:
    """Shared HTTP helpers for SDK clients."""

    def __init__(self, http: AITBCHTTPClient) -> None:
        self._http = http

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return _mapped_get(self._http, path, params=params)

    def _post(
        self,
        path: str,
        json: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return _mapped_post(self._http, path, json=json, idempotency_key=idempotency_key)


class WalletClient(_BaseClient):
    """Client for wallet-daemon wallet operations.

    These endpoints are served by apps/wallet, not by coordinator-api: the daemon mounts
    them under /v1, giving /v1/wallets/{wallet_id}/balance and /v1/wallets/{wallet_id}/send.
    Point the owning client at the wallet daemon to use them; a coordinator-api base URL has
    no /v1/wallets routes at all.
    """

    def get_balance(self, wallet_id: str) -> WalletBalance:
        """Fetch the balance for a wallet."""
        payload = self._get(f"/v1/wallets/{wallet_id}/balance")
        return WalletBalance(
            wallet_id=_str(payload.get("wallet_id") or payload.get("id")),
            address=_str(payload.get("address")),
            balance=_decimal(payload.get("balance")),
            asset=_str(payload.get("asset")),
        )

    def send_payment(
        self,
        wallet_id: str,
        recipient: str,
        amount: int,
        password: str,
        *,
        fee: int = 36,
        nonce: int | None = None,
        chain_id: str | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Sign and submit a transaction from a wallet.

        Posts to /v1/wallets/{wallet_id}/send. This used to post to
        /v1/wallets/{wallet_id}/payments, a path no service in this repo has ever served,
        with a body of {recipient_id, amount, asset} that no endpoint accepts -- so every
        call raised rather than transferring anything.

        ``amount`` and ``fee`` are integer base units, not decimal strings, matching the
        daemon's WalletTransactionRequest. ``password`` unlocks the stored key and is
        required. There is no asset parameter: the daemon selects the chain via
        ``chain_id``.

        The endpoint is admin-guarded, so the client's api_key must be the wallet daemon's
        WALLET_API_KEY.

        The endpoint requires an Idempotency-Key (#2930): pass a stable
        ``idempotency_key`` and reuse it across retries of the same logical
        payment so a lost response cannot double-send. When omitted a fresh
        key is generated per call — safe for single attempts, but retries
        must reuse an explicit key to deduplicate.
        """
        body: dict[str, Any] = {
            "password": password,
            "recipient": recipient,
            "amount": amount,
            "fee": fee,
        }
        if nonce is not None:
            body["nonce"] = nonce
        if chain_id is not None:
            body["chain_id"] = chain_id
        if payload is not None:
            body["payload"] = payload
        key = idempotency_key or f"sdk-send-{uuid4().hex}"
        return self._post(f"/v1/wallets/{wallet_id}/send", json=body, idempotency_key=key)


class RegistryClient(_BaseClient):
    """Client for coordinator-api developer/provider registry operations."""

    def get_developer(self, address: str) -> RegistryEntry:
        """Fetch a single registry entry."""
        payload = self._get(f"/v1/developers/{address}")
        return _to_registry_entry(payload)

    def list_registry(
        self,
        *,
        role: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> list[RegistryEntry]:
        """List registry entries.

        Hits ``GET /v1/developers`` — the coordinator-api registry surface.
        The server has no ``role`` filter and paginates with ``offset``, so
        ``role`` is accepted for signature compatibility but ignored, and
        ``cursor`` is honored only when it parses as an integer offset.
        """
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            try:
                params["offset"] = int(cursor)
            except (TypeError, ValueError):
                pass
        payload = self._get("/v1/developers", params=params)
        items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return []
        return [_to_registry_entry(item) for item in items if isinstance(item, dict)]

    def list_grants(self) -> list[GrantSummary]:
        """List grant proposals from the coordinator API."""
        payload = self._get("/v1/grants")
        items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise AITBCError("unexpected grants response format")
        return [
            GrantSummary(
                grant_id=_str(item.get("grant_id") or item.get("id")),
                title=_str(item.get("title")),
                status=_str(item.get("status")),
                requested_amount=_decimal(item.get("requested_amount")),
                approved_amount=_decimal(item.get("approved_amount")),
            )
            for item in items
            if isinstance(item, dict)
        ]


def _to_registry_entry(payload: dict[str, Any]) -> RegistryEntry:
    """Convert a JSON payload into a ``RegistryEntry``."""
    return RegistryEntry(
        id=_str(payload.get("id") or payload.get("entry_id")),
        name=_str(payload.get("name")),
        wallet_address=_str(payload.get("wallet_address") or payload.get("address")),
        metadata=payload.get("metadata") or {},
    )


class CoordinatorAPIClient:
    """High-level client for the AITBC coordinator API."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float = 30.0,
        max_retries: int = 3,
        wallet_url: str | None = None,
        wallet_api_key: str | None = None,
    ) -> None:
        headers = {"X-Api-Key": api_key} if api_key else {}
        http = AITBCHTTPClient(
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            max_retries=max_retries,
        )
        # Wallet routes are served by the wallet daemon, a different
        # service than coordinator-api — binding them to base_url sent
        # every wallet call to a URL that has no /v1/wallets routes.
        # wallet_url gives the sub-client its own base URL (and
        # wallet_api_key its own credential, defaulting to api_key).
        if wallet_url:
            wallet_headers = {"X-Api-Key": wallet_api_key if wallet_api_key is not None else api_key}
            wallet_http = AITBCHTTPClient(
                base_url=wallet_url,
                timeout=timeout,
                headers=wallet_headers if wallet_headers["X-Api-Key"] else {},
                max_retries=max_retries,
            )
        else:
            wallet_http = http
        self.wallet = WalletClient(wallet_http)
        self.registry = RegistryClient(http)
        self._http = http
        self._wallet_http = wallet_http

    def close(self) -> None:
        """Release the underlying HTTP connection pool(s).

        The client owns an AITBCHTTPClient and hands it to the wallet and registry
        sub-clients, but exposed no way to release it, so callers had no correct way to
        shut one down. A separately-bound wallet client is closed too.
        """
        self._http.close()
        if self._wallet_http is not self._http:
            self._wallet_http.close()

    def __enter__(self) -> CoordinatorAPIClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def health(self) -> SDKResponse:
        """Check coordinator-api health."""
        try:
            data = self._http.get("/health")
            return SDKResponse(status=200, data=data)
        except Exception as exc:  # noqa: BLE001
            return SDKResponse(status=503, error=str(exc))

    def get_grant_summary(self, grant_id: str) -> GrantSummary:
        """Fetch a grant summary."""
        payload = _mapped_get(self._http, f"/v1/grants/{grant_id}")
        return GrantSummary(
            grant_id=_str(payload.get("grant_id") or payload.get("id")),
            title=_str(payload.get("title")),
            status=_str(payload.get("status")),
            requested_amount=_decimal(payload.get("requested_amount")),
            approved_amount=_decimal(payload.get("approved_amount")),
        )


# Canonical aliases used in the builder documentation.
AITBCClient = CoordinatorAPIClient
CoordinatorClient = CoordinatorAPIClient
