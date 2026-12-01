from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from aitbc_sdk.receipts import (
    ReceiptVerification,
    SignatureValidation,
    verify_receipt,
    verify_receipts,
)


class ReceiptUpstreamError(Exception):
    """The coordinator receipt feed could not be read — callers map this
    to 502 (bad gateway), never a bare 500 (#3296)."""


class ReceiptTrustNotConfigured(Exception):
    """``TRUSTED_RECEIPT_KEY_IDS`` is unset — verification would be vacuous
    (any self-made keypair "verifies"), so the service refuses instead of
    reporting a meaningless verdict. Callers map this to 503 (#3296)."""


@dataclass
class ReceiptValidationResult:
    job_id: str
    receipt_id: str
    receipt: dict[str, Any]
    miner_signature: SignatureValidation
    coordinator_attestations: list[SignatureValidation]
    verified: bool = False
    policy_reasons: list[str] = field(default_factory=list)

    @property
    def miner_valid(self) -> bool:
        return self.miner_signature.valid

    @property
    def all_valid(self) -> bool:
        # #3296: the wallet's verdict IS the SDK's — policy_reasons
        # (missing coordinator attestation, no trust set, job_id mismatch)
        # already force verified=False inside ReceiptVerification.verified.
        # The old hand-rolled `all(att.valid ...)` read all([]) as True and
        # ignored every policy check.
        return self.verified


class ReceiptVerifierService:
    """Wraps `aitbc_sdk` receipt verification for wallet daemon workflows.

    Receipts are fetched from the coordinator's PUBLIC explorer feed
    (``GET /v1/explorer/receipts`` — ``AuthLevel.NONE`` in the route security
    matrix): the signed receipt envelope is public blockchain-explorer data.
    The owner-gated ``/v1/jobs/{id}/receipt(s)`` routes require a client JWT
    scoped to the job's owner — a service credential cannot use them, and the
    old ``X-Api-Key`` header never satisfied ``AdminOrClientDep`` anyway, so
    every call 401'd and then 500'd after in-thread retry sleeps (#3296).
    """

    _PAGE_SIZE = 200

    def __init__(
        self,
        coordinator_url: str,
        api_key: str,
        timeout: float = 10.0,
        trusted_key_ids: frozenset[str] | None = None,
    ) -> None:
        # ``api_key`` is accepted for signature compatibility but unused —
        # the explorer feed is unauthenticated by design.
        del api_key
        self._base_url = coordinator_url.rstrip("/")
        self._timeout = timeout
        self.trusted_key_ids = trusted_key_ids
        self._http: httpx.Client | None = None

    def _client(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(base_url=self._base_url, timeout=self._timeout)
        return self._http

    def close(self) -> None:
        """Release the HTTP connection pool (yield-dependency teardown)."""
        if self._http is not None:
            self._http.close()
            self._http = None

    def _require_trust(self) -> None:
        if self.trusted_key_ids is None:
            raise ReceiptTrustNotConfigured(
                "TRUSTED_RECEIPT_KEY_IDS is not configured — receipt verification would accept any self-made keypair"
            )

    def _get_receipts_page(self, job_id: str, offset: int) -> tuple[list[dict[str, Any]], int]:
        """One explorer page → (receipt payloads, raw row count).

        ``ReceiptSummary.payload`` carries the stored signed envelope
        (signature + attestations); private ``metadata`` keys are already
        stripped server-side. Rows without a dict payload are dropped but
        still count toward the offset — pagination tracks raw rows.
        """
        try:
            resp = self._client().get(
                "/v1/explorer/receipts",
                params={"job_id": job_id, "limit": self._PAGE_SIZE, "offset": offset},
            )
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ReceiptUpstreamError(f"coordinator receipt feed unavailable: {exc}") from exc
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ReceiptUpstreamError("coordinator receipt feed returned a malformed page")
        receipts = [item["payload"] for item in items if isinstance(item, dict) and isinstance(item.get("payload"), dict)]
        return receipts, len(items)

    def _iter_job_receipts(self, job_id: str) -> Iterator[dict[str, Any]]:
        """All of a job's receipt payloads, newest first (explorer orders
        ``created_at`` DESC — the first yield is the latest receipt)."""
        offset = 0
        while True:
            receipts, raw_count = self._get_receipts_page(job_id, offset)
            yield from receipts
            if raw_count < self._PAGE_SIZE:
                return
            offset += raw_count

    def verify_latest(self, job_id: str) -> ReceiptValidationResult | None:
        self._require_trust()
        for receipt in self._iter_job_receipts(job_id):
            verification = verify_receipt(
                receipt,
                self.trusted_key_ids,
                expected_job_id=job_id,
            )
            return self._to_result(verification)
        return None

    def verify_history(self, job_id: str) -> list[ReceiptValidationResult]:
        self._require_trust()
        receipts = list(self._iter_job_receipts(job_id))
        verifications = verify_receipts(receipts, self.trusted_key_ids, expected_job_id=job_id)
        return [self._to_result(item) for item in verifications]

    @staticmethod
    def _to_result(verification: ReceiptVerification) -> ReceiptValidationResult:
        return ReceiptValidationResult(
            job_id=str(verification.receipt.get("job_id")),
            receipt_id=str(verification.receipt.get("receipt_id")),
            receipt=verification.receipt,
            miner_signature=verification.miner_signature,
            coordinator_attestations=list(verification.coordinator_attestations),
            verified=verification.verified,
            policy_reasons=list(verification.policy_reasons),
        )
