"""Market RPC endpoints for AITBC blockchain"""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import itertools
import math

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from aitbc.constants import DATA_DIR
from aitbc.rate_limiting import rate_limit
from aitbc.security import SecurityAuditor, SecurityValidator

from ..chain_id import resolve_chain_id
from ..config import settings
from ..metrics import metrics_registry
from .utils import verify_request_signature, withdrawn_listing_ids

router = APIRouter()
logger = logging.getLogger(__name__)

# Security auditor for logging
security_auditor = SecurityAuditor()

# In-memory storage for market listings
_market_listings: list[dict[str, Any]] = []
_listing_seq = itertools.count(1)


async def _publish_offer_event(
    event_type: str, offer_id: str, chain_id: str, offer_data: dict[str, Any] | None = None
) -> None:
    """Publish an offer change event to the gossip topic ``offers.{chain_id}``.

    This is the v0.8.2 §B9 integration point — on market listing
    create/update/delete, an ``OfferEvent`` is published to the gossip
    broker so that trading services subscribed to ``offers.{chain_id}``
    receive real-time notifications.
    """
    try:
        from ..gossip import gossip_broker

        event: dict[str, Any] = {
            "event_type": event_type,
            "offer_id": offer_id,
            "chain_id": chain_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "source": "blockchain-node",
        }
        if offer_data is not None:
            event["offer"] = offer_data
        else:
            event["offer"] = None
        topic = f"offers.{chain_id}"
        await gossip_broker.publish(topic, event)
        logger.debug("Published offer event %s for offer %s to topic %s", event_type, offer_id, topic)
    # pluggable gossip broker publish surface is untyped
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to publish offer event: %s", e)


class MarketListing(BaseModel):
    """Market listing model"""

    listing_id: str | None = None
    seller_address: str = Field(..., description="Seller wallet address")
    item_type: str = Field(..., description="Type of item (GPU, compute, etc.)")
    # not-money: wire format. This mirrors the "price" key inside a GPU_MARKET
    # transaction payload (read at market_listings below), which is json.dumps'd
    # and keccak-hashed for signature verification. Decimal is not JSON-serializable,
    # and "0.5" != 0.5 would invalidate signatures already on chain. Hard fork -- see
    # docs/architecture/money-types-and-the-signature-boundary.md.
    price: float = Field(..., ge=0, description="Price in AIT")
    description: str = Field(..., description="Item description")
    status: str = Field(default="active", description="Listing status")
    created_at: datetime | None = None
    gpu_name: str | None = Field(default=None, description="GPU name from nvidia-smi")
    gpu_device: str | None = Field(default=None, description="GPU device index")
    gpu_uuid: str | None = Field(default=None, description="Physical GPU UUID")
    gpu_model: str | None = Field(default=None, description="GPU model name")
    memory_gb: int | None = Field(default=None, description="GPU memory in GB")
    compute_capability: str | None = Field(default=None, description="CUDA compute capability")


class MarketCreateRequest(BaseModel):
    """Request to create market listing"""

    # String fields are length-bounded: the in-memory store is per-process and
    # a listing could otherwise be as large as the request-body limit allows
    # (AUDIT-BN-MARKET-LISTING-STORE-UNBOUNDED-1).
    seller_address: str = Field(..., max_length=128)
    item_type: str = Field(..., max_length=64)
    # not-money: becomes the price field of a listing in the wire format above
    price: float
    description: str = Field(..., max_length=4000)
    gpu_name: str | None = Field(default=None, max_length=128)
    gpu_device: str | None = Field(default=None, max_length=128)
    gpu_uuid: str | None = Field(default=None, max_length=128)
    gpu_model: str | None = Field(default=None, max_length=128)
    memory_gb: int | None = None
    compute_capability: str | None = Field(default=None, max_length=32)
    # secp256k1 signature over the rest of the payload, from seller_address —
    # the write path is unauthenticated without it (#1056).
    signature: str | None = Field(default=None, max_length=512)


class MarketDeleteRequest(BaseModel):
    """Request to delete a market listing"""

    # secp256k1 signature over {"action": "market_delete", "listing_id": id},
    # from the listing's seller_address.
    signature: str | None = None


def _chain_db_path() -> Path:
    """The chain.db the listing reader opens: the configured chain's, else the legacy single-chain file.

    Resolved through ``aitbc.constants.DATA_DIR`` so ``AITBC_DATA_DIR``
    overrides apply — the previous ``/var/lib/aitbc`` literal silently
    returned empty listings on any non-default data dir (#1555). Same
    expression as ``config.py``'s ``get_db_path``.
    """
    path = DATA_DIR / "data" / resolve_chain_id() / "chain.db"
    if not path.exists():
        path = DATA_DIR / "data" / "chain.db"
    return path


def _connect_chain_db_readonly(chain_db_path: Path):
    """Open ``chain.db`` for the read-only listing RPCs (#3869).

    Prefers a ``mode=ro`` URI open plus ``PRAGMA query_only=ON``. A WAL
    store whose ``-shm`` sidecar is gone (node stopped cleanly) refuses the
    read-only open — the failure only surfaces on first schema touch, so it
    is probed here — in that case fall back to a read-write handle still
    guarded by ``query_only=ON``, exactly as the explorer's
    ``chain_db_connect`` does. The 60s timeout matches the chain.db engine
    budget (#1555).
    """
    import sqlite3

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(chain_db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=60.0)
        # Force the open: a WAL db without -shm only fails once the schema
        # is touched, not on connect.
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
    conn = sqlite3.connect(str(chain_db_path), timeout=60.0)
    conn.execute("PRAGMA query_only=ON")
    return conn


@router.get("/market/listings", summary="List market items", tags=["market"])
@rate_limit(rate=30, per=60)
def market_listings(request: Request, limit: int = 100) -> dict[str, Any]:
    """Get market listings from blockchain (bounded — newest first)."""
    # Same clamp as the other list endpoints (#1057): an unbounded SELECT used
    # to materialise every confirmed GPU_MARKET tx ever anchored (#1622).
    limit = max(1, min(limit, 500))
    _purge_expired_listings()
    try:
        metrics_registry.increment("rpc_market_listings_total")

        # Read GPU_MARKET transactions from blockchain
        chain_db_path = _chain_db_path()

        listings = []
        if chain_db_path.exists():
            # Read-only handle (#3869): mode=ro URI + query_only=ON, with a
            # query_only-guarded rw fallback for WAL stores missing -shm.
            conn = _connect_chain_db_readonly(chain_db_path)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, sender, payload, timestamp FROM \"transaction\" WHERE type = 'GPU_MARKET' AND status = 'confirmed' ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()
            conn.close()

            parsed: list[tuple[Any, str | None, dict[str, Any], Any]] = []
            for tx_id, sender, payload_json, timestamp in rows:
                try:
                    payload = json.loads(payload_json) if payload_json else {}
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict):
                    parsed.append((tx_id, sender, payload, timestamp))

            # Only a seller's own cancel or `replaces` hides a listing (M-1).
            withdrawn = withdrawn_listing_ids((tx_id, sender, payload) for tx_id, sender, payload, _ in parsed)

            for tx_id, sender, payload, timestamp in parsed:
                listing_id = f"tx_{tx_id}"
                if listing_id in withdrawn:
                    continue
                listings.append(_onchain_listing_dict(tx_id, sender, payload, timestamp))

        # Merge on-chain and in-memory listings, newest first, then apply the
        # clamp to the combined result — the SQL LIMIT alone never bounded the
        # response once every in-memory listing was appended after it (#2655).
        listings.extend(_market_listings)
        listings.sort(key=lambda listing: _listing_created_key(listing.get("created_at")), reverse=True)
        listings = listings[:limit]

        return {"listings": listings, "total": len(listings), "timestamp": datetime.now(UTC).isoformat()}
    except HTTPException:
        raise
    except Exception as e:
        metrics_registry.increment("rpc_market_listings_errors_total")
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


# #1946: bound the in-memory listing store — every create appends and
# gossips, and the seller "auth" is a self-chosen keypair, so writes are
# effectively anonymous.
_MARKET_LISTINGS_MAX = 10_000
# AUDIT-BN-MARKET-LISTING-STORE-UNBOUNDED-1: the global cap alone lets one
# throwaway key fill the store and 429 every other seller until restart, and
# nothing bounded entry size or age. Per-seller cap, field length limits
# (on MarketCreateRequest), and a TTL eviction on every access.
_MARKET_LISTINGS_PER_SELLER_MAX = 200
_MARKET_LISTING_TTL_SECONDS = 7 * 86400


def _purge_expired_listings() -> None:
    """Evict in-memory listings older than the TTL. Entries without a
    ``created_ts`` (written before the field existed, or by tests) are kept —
    they cannot be proven expired."""
    cutoff = datetime.now(UTC).timestamp() - _MARKET_LISTING_TTL_SECONDS
    kept = []
    for listing in _market_listings:
        try:
            ts = listing.get("created_ts")
            expired = ts is not None and float(ts) < cutoff
        except (TypeError, ValueError):
            expired = False
        if not expired:
            kept.append(listing)
    if len(kept) != len(_market_listings):
        _market_listings[:] = kept


def _seller_listing_count(seller_address: str) -> int:
    """Live listings held by ``seller_address`` (case-insensitive — the same
    key controls every casing of its address)."""
    seller = seller_address.lower()
    return sum(1 for listing in _market_listings if str(listing.get("seller_address", "")).lower() == seller)


def _listing_created_key(value: Any) -> float:
    """Orderable timestamp for a listing's ``created_at`` across the mixed
    shapes the two sources produce (ISO strings, sqlite timestamps, numbers)."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


@router.post("/market/create", summary="Create market listing", tags=["market"])
@rate_limit(rate=10, per=60)
async def market_create(request: MarketCreateRequest, req: Request) -> dict[str, Any]:
    """Create a new market listing"""
    _purge_expired_listings()
    try:
        metrics_registry.increment("rpc_market_create_total")
        if len(_market_listings) >= _MARKET_LISTINGS_MAX:
            raise HTTPException(status_code=429, detail="market listing capacity reached")

        # The seller must prove it controls seller_address: sign every other
        # field of the payload. Unsigned writes used to publish under any
        # address into the public listing (#1056).
        unsigned = {k: v for k, v in request.model_dump().items() if k != "signature"}
        if not request.signature or not verify_request_signature(
            request.seller_address, request.signature, {"action": "market_create", **unsigned}
        ):
            security_auditor.log_event(
                action="market_create_bad_signature",
                details={"seller_address": request.seller_address},
                severity="WARNING",
            )
            raise HTTPException(status_code=403, detail="seller signature required")

        # Per-seller cap: one keypair must not be able to exhaust the shared
        # store (AUDIT-BN-MARKET-LISTING-STORE-UNBOUNDED-1).
        if _seller_listing_count(request.seller_address) >= _MARKET_LISTINGS_PER_SELLER_MAX:
            security_auditor.log_event(
                action="market_create_seller_cap",
                details={"seller_address": request.seller_address},
                severity="WARNING",
            )
            raise HTTPException(status_code=429, detail="seller listing capacity reached")

        # Security validation: the listing price must be finite before it
        # reaches validate_amount — Decimal(str(inf)) used to pass and a
        # stored inf/nan then broke /market/listings JSON serialisation for
        # the listing's whole TTL (#3087).
        if not math.isfinite(request.price):
            security_auditor.log_event(
                action="market_create_nonfinite_price",
                details={"price": str(request.price)},
                severity="WARNING",
            )
            raise HTTPException(status_code=400, detail="Invalid price: must be a finite number")

        # validate_amount also caps the magnitude (SecurityValidator.MAX_AMOUNT)
        # — the node-side bound on the stored price.
        if not SecurityValidator.validate_amount(request.price):
            security_auditor.log_event(
                action="market_create_invalid_amount", details={"price": request.price}, severity="WARNING"
            )
            raise HTTPException(status_code=400, detail="Invalid price: must be a non-negative number")

        # Sanitize description
        description = SecurityValidator.sanitize_html(request.description)

        security_auditor.log_event(
            action="market_listing_created",
            details={"seller_address": request.seller_address, "item_type": request.item_type, "price": request.price},
            severity="INFO",
        )

        # Generate unique listing ID
        listing_id = f"listing_{next(_listing_seq):03d}"

        # Create new listing
        new_listing = {
            "listing_id": listing_id,
            "seller_address": request.seller_address,
            "item_type": request.item_type,
            "price": request.price,
            "description": description,
            "gpu_name": request.gpu_name,
            "gpu_device": request.gpu_device,
            "gpu_uuid": request.gpu_uuid,
            "gpu_model": request.gpu_model or request.gpu_name,
            "memory_gb": request.memory_gb,
            "compute_capability": request.compute_capability,
            "status": "active",
            "created_at": datetime.now(UTC).isoformat(),
            "created_ts": datetime.now(UTC).timestamp(),
        }

        # Add to storage
        _market_listings.append(new_listing)

        # Publish offer created event to gossip (v0.8.2 §B9)
        await _publish_offer_event("created", listing_id, settings.chain_id, new_listing)

        return {
            "listing_id": listing_id,
            "status": "created",
            "message": "Market listing created successfully",
            "listing": new_listing,
        }

    except HTTPException:
        raise
    except Exception as e:
        metrics_registry.increment("rpc_market_create_errors_total")
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


def _onchain_listing_dict(tx_id: Any, sender: str | None, payload: dict[str, Any], timestamp: Any) -> dict[str, Any]:
    """The listing shape /market/listings emits for one confirmed GPU_MARKET row."""
    return {  # not-money: ratio, threshold or configuration default — not an amount of money
        "listing_id": f"tx_{tx_id}",
        "seller_address": sender,
        "provider_address": payload.get("provider_address") or sender,
        "service_type": payload.get("service_type", ""),
        "model": payload.get("model", ""),
        "item_type": payload.get("item_type", "GPU"),
        "price": payload.get("price", 0.0),
        "price_unit": payload.get("price_unit", ""),
        "description": payload.get("description", ""),
        "deployment_type": payload.get("deployment_type", ""),
        "gpu_name": payload.get("gpu_name", ""),
        "gpu_device": payload.get("gpu_device", ""),
        "gpu_uuid": payload.get("gpu_uuid", ""),
        "gpu_model": payload.get("gpu_model") or payload.get("gpu_name", ""),
        "memory_gb": payload.get("memory_gb"),
        "disk_quota_mb": payload.get("disk_quota_mb"),
        "compute_capability": payload.get("compute_capability", ""),
        "endpoint": payload.get("endpoint", ""),
        "status": "active",
        "created_at": timestamp or datetime.now(UTC).isoformat(),
    }


def _get_onchain_listing(listing_id: str) -> dict[str, Any] | None:
    """Resolve a ``tx_<id>`` listing id against chain.db (#2656).

    Returns the same dict shape ``/market/listings`` emits, or None when the
    id is not a confirmed, non-withdrawn GPU_MARKET transaction. The LIKE
    prefilter only narrows the candidate rows — ``withdrawn_listing_ids``
    still decides withdrawal exactly, and extra matches are ignored.
    """
    tx_id = listing_id[3:]
    if not tx_id.isdigit():
        return None
    chain_db_path = _chain_db_path()
    if not chain_db_path.exists():
        return None
    conn = _connect_chain_db_readonly(chain_db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT id, sender, payload, timestamp FROM "transaction" '
            "WHERE type = 'GPU_MARKET' AND status = 'confirmed' "
            "AND (CAST(id AS TEXT) = ? OR payload LIKE ?)",
            (tx_id, f"%{listing_id}%"),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    parsed: list[tuple[Any, str | None, dict[str, Any], Any]] = []
    for row_id, sender, payload_json, timestamp in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            parsed.append((row_id, sender, payload, timestamp))

    # Only a seller's own cancel or `replaces` hides a listing (M-1) — same
    # rule as the list route.
    withdrawn = withdrawn_listing_ids((row_id, sender, payload) for row_id, sender, payload, _ in parsed)
    for row_id, sender, payload, timestamp in parsed:
        if f"tx_{row_id}" == listing_id and f"tx_{row_id}" not in withdrawn:
            return _onchain_listing_dict(row_id, sender, payload, timestamp)
    return None


@router.get("/market/listing/{listing_id}", summary="Get market listing by ID", tags=["market"])
@rate_limit(rate=30, per=60)
def market_get_listing(listing_id: str, req: Request) -> dict[str, Any]:
    """Get a specific market listing"""
    _purge_expired_listings()
    try:
        metrics_registry.increment("rpc_market_get_total")

        # Find listing — in-memory first, then on-chain tx_<id> (#2656).
        for listing in _market_listings:
            if listing.get("listing_id") == listing_id:
                return {"listing": listing, "found": True}

        if listing_id.startswith("tx_"):
            onchain = _get_onchain_listing(listing_id)
            if onchain is not None:
                return {"listing": onchain, "found": True}

        raise HTTPException(status_code=404, detail="Listing not found")

    except HTTPException:
        raise
    except Exception as e:
        metrics_registry.increment("rpc_market_get_errors_total")
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.delete("/market/listing/{listing_id}", summary="Delete market listing", tags=["market"])
@rate_limit(rate=20, per=60)
async def market_delete_listing(listing_id: str, req: Request, body: MarketDeleteRequest | None = None) -> dict[str, Any]:
    """Delete a market listing"""
    _purge_expired_listings()
    try:
        metrics_registry.increment("rpc_market_delete_total")

        # Only the listing's seller may remove it — signature over the delete
        # intent from the stored seller_address (#1056).
        for i, listing in enumerate(_market_listings):
            if listing.get("listing_id") == listing_id:
                signature = body.signature if body else None
                if not signature or not verify_request_signature(
                    listing.get("seller_address", ""),
                    signature,
                    {"action": "market_delete", "listing_id": listing_id},
                ):
                    security_auditor.log_event(
                        action="market_delete_bad_signature",
                        details={"listing_id": listing_id},
                        severity="WARNING",
                    )
                    raise HTTPException(status_code=403, detail="seller signature required")
                _market_listings.pop(i)
                # Publish offer deleted event to gossip (v0.8.2 §B9)
                await _publish_offer_event("deleted", listing_id, settings.chain_id)
                return {"listing_id": listing_id, "status": "deleted", "message": "Market listing deleted successfully"}

        raise HTTPException(status_code=404, detail="Listing not found")

    except HTTPException:
        raise
    except Exception as e:
        metrics_registry.increment("rpc_market_delete_errors_total")
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
