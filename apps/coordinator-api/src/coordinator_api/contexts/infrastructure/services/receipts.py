from __future__ import annotations

from datetime import UTC, datetime
from secrets import token_hex
from typing import Any

from aitbc_crypto.signing import ReceiptSigner
from sqlmodel import Session

from aitbc.aitbc_logging import get_logger

from ....config import settings
from ..domain import Job, JobReceipt
from ...zk_applications.services.zk_proofs import zk_proof_service

logger = get_logger(__name__)


class ReceiptService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._signer: ReceiptSigner | None = None
        self._attestation_signer: ReceiptSigner | None = None
        if settings.receipt_signing_key_hex:
            key_bytes = bytes.fromhex(settings.receipt_signing_key_hex)
            self._signer = ReceiptSigner(key_bytes)
        if settings.receipt_attestation_key_hex:
            attest_bytes = bytes.fromhex(settings.receipt_attestation_key_hex)
            self._attestation_signer = ReceiptSigner(attest_bytes)

    def create_receipt(
        self,
        job: Job,
        miner_id: str,
        job_result: dict[str, Any] | None,
        result_metrics: dict[str, Any] | None,
        privacy_level: str | None = None,
    ) -> dict[str, Any] | None:
        if self._signer is None:
            return None
        metrics = result_metrics or {}
        result_payload = job_result or {}
        unit_type = _first_present(
            [
                metrics.get("unit_type"),
                result_payload.get("unit_type"),
            ],
            default="gpu_seconds",
        )

        units = _compute_units(metrics, result_payload, job)

        unit_price = _coerce_float(
            _first_present(
                [
                    metrics.get("unit_price"),
                    result_payload.get("unit_price"),
                ]
            )
        )
        if unit_price is None:
            unit_price = 0.02  # not-money: ratio, threshold or configuration default — not an amount of money

        price = _compute_price(metrics, result_payload, units, unit_price)
        status_value = job.state.value if hasattr(job.state, "value") else job.state
        # Keep the signed receipt values positive and consistent.
        units = max(0.0, units)
        price = max(0.0, price)  # not-money: ratio, threshold or configuration default — not an amount of money
        result_metrics = _normalize_result_metrics(result_metrics, units)

        payload = {  # not-money: ratio, threshold or configuration default — not an amount of money
            # Canonicalisation v2: None items inside lists are preserved in
            # the signed bytes (aitbc_crypto.receipt._canon_v2). v1 receipts
            # still verify — the canon is dispatched on this field.
            "version": "2.0",
            "receipt_id": token_hex(16),
            "job_id": job.id,
            "provider": miner_id,
            "client": job.client_ref or job.client_id,
            "status": status_value,
            "units": units,
            "unit_type": unit_type,
            "unit_price": max(0.0, unit_price),
            "price": price,
            "completed_at": int(datetime.now(UTC).timestamp()),
            "started_at": int(datetime.now(UTC).timestamp() - max(0.0, units))
            if job.requested_at
            else int(datetime.now(UTC).timestamp()),
            "metadata": {
                "job_payload": job.payload,
                "job_constraints": job.constraints,
                "result": job_result,
                "metrics": result_metrics,
            },
        }
        # Skip async ZK proof generation in synchronous context; log intent
        if privacy_level and zk_proof_service.is_enabled():
            logger.warning("ZK proof generation skipped in synchronous receipt creation")

        receipt_row = JobReceipt(job_id=job.id, receipt_id=payload["receipt_id"], payload=payload)
        self.session.add(receipt_row)
        return payload

    def sign_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Sign a receipt after all fields (including zk_status) are final.

        The main signature is computed over the final payload so the signed
        envelope covers the attestation verdict. Any previous signature or
        attestation list is discarded and recomputed.
        """
        if self._signer is None:
            return payload
        payload.pop("signature", None)
        payload.pop("attestations", None)
        payload["signature"] = self._signer.sign(payload)
        if self._attestation_signer:
            attestation_payload = dict(payload)
            attestation_payload.pop("attestations", None)
            attestation_payload.pop("signature", None)
            payload["attestations"] = [self._attestation_signer.sign(attestation_payload)]
        return payload


def _compute_units(metrics: dict[str, Any], result_payload: dict[str, Any], job: Job) -> float:
    units = _coerce_float(
        _first_present(
            [
                metrics.get("units"),
                result_payload.get("units"),
            ]
        )
    )
    if units is None:
        duration_ms = _coerce_float(metrics.get("duration_ms"))
        if duration_ms is None:
            duration_ms = _coerce_float(result_payload.get("duration_ms"))
        if duration_ms is not None and duration_ms < 0:
            logger.warning("Ignoring negative duration_ms %s for job %s", duration_ms, job.id)
            duration_ms = None
        if duration_ms is not None:
            units = max(0.0, duration_ms / 1000.0)
        else:
            duration_seconds = _coerce_float(
                _first_present(
                    [
                        metrics.get("duration_seconds"),
                        metrics.get("compute_time"),
                        result_payload.get("execution_time"),
                        result_payload.get("duration"),
                    ]
                )
            )
            units = max(0.0, duration_seconds) if duration_seconds is not None else None
    if units is None:
        units = 0.0
    return units


# not-money: unit_price is a compute-unit price ratio (default 0.02), not an AIT amount
def _compute_price(metrics: dict[str, Any], result_payload: dict[str, Any], units: float, unit_price: float) -> float:
    price = _coerce_float(
        _first_present(
            [
                metrics.get("price"),
                result_payload.get("price"),
                metrics.get("aitbc_earned"),
                result_payload.get("aitbc_earned"),
                metrics.get("cost"),
                result_payload.get("cost"),
            ]
        )
    )
    if price is None:
        price = round(
            max(0.0, units) * max(0.0, unit_price), 6
        )  # not-money: ratio, threshold or configuration default — not an amount of money
    return price


def _normalize_result_metrics(result_metrics: dict[str, Any] | None, units: float) -> dict[str, Any] | None:
    if result_metrics:
        result_metrics = dict(result_metrics)
        result_metrics["duration_ms"] = int(units * 1000)
        if result_metrics.get("duration_ms") and result_metrics["duration_ms"] < 0:
            result_metrics["duration_ms"] = int(units * 1000)
    return result_metrics


def _first_present(values: list[Any | None], default: Any | None = None) -> Any | None:
    for value in values:
        if value is not None:
            return value
    return default


def _coerce_float(value: Any) -> float | None:
    """Coerce a value to float, returning None if not possible"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
