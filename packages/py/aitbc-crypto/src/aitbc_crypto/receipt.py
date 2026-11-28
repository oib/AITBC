from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from pydantic import BaseModel


class Receipt(BaseModel):
    version: str
    receipt_id: str
    job_id: str
    provider: str
    client: str
    units: float
    unit_type: str
    started_at: int
    completed_at: int
    # not-money: wire format. canonical_json() + sha256() below produce the receipt
    # hash that is signed and verified (including in the ZK circuits). Decimal is not
    # JSON-serializable, and a string would change the hash of every receipt already
    # issued. Changing this is a protocol change.
    price: float | None = None
    model: str | None = None
    prompt_hash: str | None = None
    duration_ms: int | None = None
    artifact_hash: str | None = None
    coordinator_id: str | None = None
    nonce: str | None = None
    chain_id: int | None = None
    metadata: dict[str, Any] | None = None


def _canon_v2(receipt: dict[str, Any]) -> bool:
    """Whether the payload opts into canonicalisation v2.

    v2 keeps ``None`` items inside lists (only ``None`` *dict values* are
    dropped). v1 filtered ``None`` out of lists too, which made
    ``["x", None, "y"]`` and ``["x", "y"]`` hash identically — two
    different payloads, one signature. Receipts declare their canon via
    the ``version`` field already inside the signed payload, so signer
    and verifier always agree; anything below major version 2 — including
    a missing or unparseable version — keeps the legacy rules so receipts
    already issued continue to verify.
    """
    version = receipt.get("version") if isinstance(receipt, dict) else None
    if not isinstance(version, str):
        return False
    major = version.split(".", 1)[0].strip()
    return major.isdigit() and int(major) >= 2


def canonical_json(receipt: dict[str, Any]) -> str:
    keep_list_nones = _canon_v2(receipt)

    def remove_none(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: remove_none(v) for k, v in obj.items() if v is not None}
        if isinstance(obj, list):
            items = [remove_none(x) for x in obj]
            return items if keep_list_nones else [x for x in items if x is not None]
        return obj

    cleaned = remove_none(receipt)
    return json.dumps(cleaned, separators=(",", ":"), sort_keys=True)


def receipt_hash(receipt: dict[str, Any]) -> bytes:
    data = canonical_json(receipt).encode("utf-8")
    return sha256(data).digest()
