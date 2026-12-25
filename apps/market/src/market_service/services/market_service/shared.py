"""
Shared module-level helpers and constants for the market service.
Extracted verbatim from the former monolithic market_service module (#1867).
"""

import asyncio
import hashlib
import hmac
import ipaddress
import math
import os
import re
import socket
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import and_, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market import OfferStatus

from ...domain.market import IpfsRentalToken, MarketJob, MarketOffer, SoftwareService
from ...domain.offer_status import try_to_offer_status


logger = get_logger(__name__)


# Expected failure surface for the best-effort fallbacks below: filesystem/OS
# errors, HTTP/RPC I/O (httpx, incl. the lazily-imported health probes),
# sqlalchemy storage errors, lazy imports, request/JSON/Decimal decode
# (ValueError/InvalidOperation), and data-shape errors. RuntimeError covers
# abort-style raises a caller re-aborts with; genuine BaseExceptions still
# propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    SQLAlchemyError,
)


class AmbiguousOfferIdError(ValueError):
    """#2610: ``offer_id`` matched multiple SoftwareService rows — the
    ``scalar_one_or_none`` lookup cannot pick an authority. A ValueError so
    best-effort callers in ``_OPS_ERRORS`` (e.g. ``_offer_provider_address``)
    still degrade to their documented fallback."""


class OfferIdConflictError(Exception):
    """#2610: a registration claimed an ``offer_id`` another SoftwareService
    row already holds. Mapped to HTTP 409 by the offer routes."""


# #1673: caller-supplied ttl_seconds reaches ``timedelta(seconds=...)`` when
# expires_at is derived — an unbounded value like 1e18 overflows the C long
# inside timedelta and answers 500. Jobs are short-lived by design; one year
# is the sane ceiling.
MAX_JOB_TTL_SECONDS = 31_536_000

# Same 1e15 ceiling the exchange/trading money validators use — an
# unbounded payment.amount (1e18/1e30 accepted pre-fix) has no sane
# interpretation and only risks downstream overflow (#1673-class).
# #2857: the money columns are Numeric(20,8) — precision 20, scale 8 leaves
# 12 integer digits, so the true ceiling is 999999999999.99999999. The old
# 1e15 bound passed validation but overflowed the column on Postgres (500
# after validation) and lost precision under SQLite float affinity.
MAX_PAYMENT_AMOUNT = Decimal("999999999999.99999999")

# Shop bearer tokens authorize in-flight work only; terminal lifecycle states
# must not admit new shop calls (#1817, #1597 residual).
_ACCESS_TOKEN_ACTIVE_STATES = frozenset({"QUEUED", "RUNNING"})

# #1835 F7: cap dispute opens per job — each open freeze stalls the sweeper,
# so unbounded re-arms are a settlement-griefing vector.
_MAX_JOB_DISPUTES = 3


def _validated_job_ttl(value: Any) -> int:
    """Normalize ``ttl_seconds`` to a bounded int, or raise ValueError (#1673).

    Accepts ints, integral floats and digit strings (the JSON body arrives as
    a plain dict, so pydantic never sees it). Rejects bools, non-integral
    floats, NaN/Infinity, non-numeric strings, and anything outside
    ``1..MAX_JOB_TTL_SECONDS``.
    """
    if isinstance(value, bool):
        raise ValueError("ttl_seconds must be an integer")
    if isinstance(value, int):
        ttl = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError("ttl_seconds must be a whole number of seconds")
        ttl = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise ValueError("ttl_seconds must be an integer")
        ttl = int(text)
    else:
        raise ValueError("ttl_seconds must be an integer")
    if not 1 <= ttl <= MAX_JOB_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between 1 and {MAX_JOB_TTL_SECONDS}")
    return ttl


def _finite_decimal(value: Any, field: str) -> Decimal:
    """Parse a caller-supplied decimal and require it finite (#1676-class).

    The booking/offer bodies arrive as plain dicts, so literal ``NaN`` /
    ``Infinity`` JSON floats reach here as Python floats — and
    ``Decimal(str(float("nan")))`` happily yields ``Decimal("NaN")``, which
    would otherwise be persisted on the bid/offer row and posted to the
    on-chain escrow payload. Reject non-finite values before they land.
    """
    try:
        parsed = Decimal(str(value))
    except Exception as e:
        raise ValueError(f"{field} must be a valid number") from e
    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    return parsed


# Capacity is a count of allocatable units (vCPU-equivalents / slots), not
# money — but an unbounded caller-supplied magnitude still poisons every
# aggregate that sums it (#2616). Generous bound: no real listing nears it.
MAX_OFFER_CAPACITY = 1_000_000


def _validated_capacity(value: Any) -> int:
    """``capacity`` must be a non-negative integral count within bounds."""
    if isinstance(value, bool):
        raise ValueError("capacity must be a non-negative integer")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("capacity must be a whole number")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError("capacity must be a non-negative integer") from None
    if parsed < 0 or parsed > MAX_OFFER_CAPACITY:
        raise ValueError(f"capacity must be between 0 and {MAX_OFFER_CAPACITY}")
    return parsed


def _money_decimal(value: Any, field: str) -> Decimal:
    """Finite + bounded money field: ``0 <= value <= MAX_PAYMENT_AMOUNT``.

    Same ceiling the job-payment validator and the exchange offer/book price
    bound use — a finite-but-absurd magnitude (1e30) has no sane interpretation
    and overflows Numeric(20,8) on stricter backends.
    """
    parsed = _finite_decimal(value, field)
    if parsed < 0:
        raise ValueError(f"{field} must be non-negative")
    if parsed > MAX_PAYMENT_AMOUNT:
        raise ValueError(f"{field} must not exceed {MAX_PAYMENT_AMOUNT}")
    return parsed


# Billing-price units a SoftwareService may publish — the closed vocabulary
# the metered-cost formulas and the CLI/MCP offer commands understand.
# ``per_hour`` covers the on-chain GPU mapping; the rest mirror the CLI
# ``--price-unit`` Choice list.
_VALID_PRICE_UNITS = frozenset(
    {
        "per_1k_tokens",
        "per_audio_min",
        "per_gb",
        "per_processing_hour",
        "per_minute",
        "per_day",
        "per_hour",
    }
)


def _validate_software_pricing(data: dict[str, Any]) -> dict[str, Any]:
    """#2856: validate ``price``/``price_unit`` on software registration.

    ``price`` feeds the #2608 listed-price floor and metered billing — a
    NaN/negative/oversized value persists silently and disables the floor
    for that offer. ``price_unit`` selects the billing formula, so it must
    come from the known-unit vocabulary. Runs on the allow-listed
    registration dict before the upsert; mutates ``price`` to Decimal."""
    if data.get("price") is not None:
        data["price"] = _money_decimal(data["price"], "price")
    price_unit = data.get("price_unit")
    if price_unit is not None and (not isinstance(price_unit, str) or price_unit not in _VALID_PRICE_UNITS):
        raise ValueError(f"price_unit must be one of {sorted(_VALID_PRICE_UNITS)}")
    return data


def _validate_booking_numbers(booking_data: dict[str, Any]) -> None:
    """Reject non-finite money/duration fields on an offer booking.

    Runs before the offer CAS claim so a bad payload cannot leave the offer
    flipped to ``booked`` with no bid behind it.
    """
    for field in ("price", "amount"):
        if booking_data.get(field) is not None:
            _money_decimal(booking_data[field], field)
    duration = booking_data.get("duration_hours")
    if duration is not None:
        try:
            hours = float(duration)
        except (TypeError, ValueError) as e:
            raise ValueError("duration_hours must be a number") from e
        if not math.isfinite(hours):
            raise ValueError("duration_hours must be finite")


def _resolve_bid_price(booking_data: dict[str, Any], offer_price: Any) -> Decimal:
    """Effective bid price for an offer booking, bounded to the offer's ask.

    #1914: ``complete_bid`` only enforces ``tx_value >= ait_to_units(bid.price)``
    # when that value is positive, so a zero (or under-ask) price lets any
    # confirmed buyer→provider tx — even a 0-value one — settle the bid and
    # delist the offer as paid. The bid price must therefore be strictly
    # positive and at least the offer's advertised price. Runs before the
    # offer CAS claim (via ``book_offer``) so a rejected price cannot strand
    # the offer ``booked`` with no bid.
    """
    price = _money_decimal(booking_data.get("price", offer_price or 0), "price")
    if price <= 0:
        raise ValueError("bid price must be positive")
    ask = _money_decimal(offer_price, "offer price") if offer_price is not None else Decimal(0)
    if price < ask:
        raise ValueError(f"bid price {price} is below the offer price {ask}")
    return price


def max_page_size() -> int:
    """Server-side ceiling for list endpoints (MARKET_MAX_PAGE_SIZE, default 500).

    Read per call so tests and env reloads take effect without a restart.
    """
    try:
        return max(1, int(os.getenv("MARKET_MAX_PAGE_SIZE", "500")))
    except ValueError:
        return 500


def _env_ttl_seconds(name: str, default: int) -> int:
    """Read a TTL env var in seconds; invalid values fall back to default."""
    try:
        return max(60, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def bid_ttl_seconds() -> int:
    """Pending-bid lifetime before the sweeper expires it (#1554)."""
    return _env_ttl_seconds("MARKET_BID_TTL_SECONDS", 24 * 3600)


def offer_reservation_ttl_seconds() -> int:
    """Reserved/booked offer hold lifetime before release (#1554)."""
    return _env_ttl_seconds("MARKET_OFFER_RESERVATION_TTL_SECONDS", 24 * 3600)


def match_reservation_ttl_seconds() -> int:
    """Match-reservation hold lifetime (#2612).

    A match only proves a buyer signed the request — no deposit or pending
    bid is required yet — so its hold on the offer is deliberately shorter
    than a booked reservation. ``MARKET_MATCH_RESERVATION_TTL_SECONDS``
    overrides; default 1 hour.
    """
    return _env_ttl_seconds("MARKET_MATCH_RESERVATION_TTL_SECONDS", 3600)


def _pin_sample_limit() -> int:
    """Max pin/ls lines the offer health check counts (HEALTH_PIN_SAMPLE_LIMIT)."""
    try:
        return max(1, int(os.getenv("HEALTH_PIN_SAMPLE_LIMIT", "10000")))
    except ValueError:
        return 10000


async def _count_pin_lines(pin_resp: Any) -> int:
    """Count non-empty pin/ls lines as a bounded stream — never reads the body whole."""
    count = 0
    async for line in pin_resp.aiter_lines():
        if line.strip():
            count += 1
            if count >= _pin_sample_limit():
                break
    return count


_SECRET_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def hash_access_secret(secret: str) -> str:
    """SHA-256 hex digest of an access secret — the only form stored at rest."""
    return hashlib.sha256(secret.encode()).hexdigest()


def is_hashed_secret(value: str) -> bool:
    """True when a stored access_secret is already a sha256 hexdigest.

    token_urlsafe(32) plaintext is at most 43 chars and can contain '-_',
    so a 64-char lowercase-hex value is unambiguously a digest.
    """
    return bool(_SECRET_HASH_RE.match(value or ""))


def _secret_matches(stored: str, provided: str) -> bool:
    """Constant-time secret check that tolerates pre-hash plaintext rows.

    The plaintext path is insurance for databases restored from a
    pre-migration backup — remove it at the next secret rotation.
    """
    candidate = hash_access_secret(provided) if is_hashed_secret(stored) else provided
    return hmac.compare_digest(stored, candidate)


def _rating_created_at(value: Any) -> datetime:
    """Normalize a remote rating timestamp to the column's naive-UTC convention.

    ServiceRating.created_at is stored naive (``now(UTC).replace(tzinfo=None)``).
    Remote payloads are uncontrolled: an offset-aware ISO string would make the
    ``remote_created > existing.created_at`` comparison raise TypeError and abort
    the whole sync batch.
    """
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _coerce_remote_rating(value: Any) -> float:
    """Validate a remote rating before it is persisted (MKT-RATING-1, #1446).

    ``add_service_rating`` enforces ``1.0 <= rating <= 5.0`` on the local
    submit path, but ``sync_ratings_from_remote`` used to store whatever a
    peer sent — out-of-range, non-finite, or non-numeric values were folded
    straight into ``avg_rating``/``rating_count``. Remote payloads are
    uncontrolled, so the same range check runs here; the coerced float (not
    the raw value) is what gets stored, matching the column type. Raises
    ``ValueError`` so the caller counts the row as failed.
    """
    if isinstance(value, bool):
        raise ValueError(f"remote rating must be a number, got {value!r}")
    try:
        rating = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"remote rating is not numeric: {value!r}") from e
    if not math.isfinite(rating) or not 1.0 <= rating <= 5.0:
        raise ValueError(f"remote rating {rating!r} outside [1.0, 5.0]")
    return rating


# Keys a market job row may expose to the unauthenticated feed
# (GET /v1/market/jobs and GET /v1/market/jobs/{job_id}). An allow-list, not
# a block-list: customer file details and rental identifiers — payload.*,
# constraints.*, buyer_address, access_key, client_id/client_ref — never
# leave the service without authentication. The owner/provider views return
# the full _job_to_dict record behind auth, so fields added to the full
# serializer stay private by default.
PUBLIC_JOB_FIELDS = (
    "job_id",
    "offer_id",
    "plugin_id",
    "service_type",
    "model",
    "provider_address",
    "state",
    "ttl_seconds",
    "requested_at",
    "expires_at",
    "completed_at",
    "error",
    "result",
    "receipt",
    "payment_id",
    "payment_status",
    "payment_amount",
    "payment_token",
    "escrow_contract_id",
    "tx_hash",
    "refund_tx_hash",
    "created_at",
    "updated_at",
)

# Nested payment object: settlement hashes and status are public chain data;
# escrow_address/refund_address tie the row to the customer's wallets and
# meta_data is free-form, so all three stay out.
PUBLIC_PAYMENT_FIELDS = (
    "payment_id",
    "job_id",
    "amount",
    "currency",
    "status",
    "payment_method",
    "transaction_hash",
    "refund_transaction_hash",
    "created_at",
    "updated_at",
    "escrowed_at",
    "released_at",
    "refunded_at",
    "expires_at",
)


def coerce_offer_expires_at(value: Any) -> datetime | None:
    """Normalize a caller-supplied ``expires_at`` to naive UTC (#1554).

    The column is a plain ``DateTime``; the codebase convention is naive-UTC
    (#1575), so an aware input is converted and a bare string is parsed here
    so a malformed value fails as a 400 ValueError instead of a 500.
    """
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("expires_at must be an ISO-8601 datetime")
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def offer_listing_expired(offer: MarketOffer, now: datetime | None = None) -> bool:
    """True when an AVAILABLE-state offer is past its ``expires_at`` (#1554).

    Only the available listing lapses — booked/reserved holds have their own
    ``_reserved_until`` deadline and in_use rows run paid work.
    """
    exp = offer.expires_at
    if exp is None:
        return False
    if try_to_offer_status(offer.status) is not OfferStatus.AVAILABLE:
        return False
    if exp.tzinfo is not None:
        exp = exp.replace(tzinfo=None)
    now = now or datetime.now(UTC).replace(tzinfo=None)
    return exp < now


async def _get_by_caller_id(session: AsyncSession, model: Any, data: dict[str, Any]) -> Any | None:
    """Return the row a caller-supplied ``id`` already names (#1553).

    These create paths splat the request body into the model, so ``id`` is a
    natural idempotency key: a retry must replay the existing row, not die on
    the primary key or stack a duplicate.
    """
    rid = data.get("id")
    if rid is None:
        return None
    return await session.get(model, str(rid))


async def _replay_after_integrity_conflict(session: AsyncSession, model: Any, data: dict[str, Any]) -> Any | None:
    """Roll back a lost first-write race and return the winner's row (#1553)."""
    await session.rollback()
    return await _get_by_caller_id(session, model, data)


def public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    """Redact a ``_job_to_dict`` row for the unauthenticated market feed."""
    view = {key: job[key] for key in PUBLIC_JOB_FIELDS if key in job}
    if "payment" in job:
        payment = job["payment"]
        view["payment"] = (
            {key: payment[key] for key in PUBLIC_PAYMENT_FIELDS if key in payment} if isinstance(payment, dict) else payment
        )
    return view


def operator_job_view(job: dict[str, Any]) -> dict[str, Any]:
    """Full ``_job_to_dict`` row for the operator tier minus ``payload.access_secret``.

    The stored value is a sha256 digest today, but it is still credential
    material — write-only, never read back (#2670). The rest of ``payload``
    (cid, access_key, endpoints) stays for ops debugging; party-scoped
    views (signed buyer/provider, access credential) keep the full record.
    """
    view = dict(job)
    payload = view.get("payload")
    if isinstance(payload, dict) and "access_secret" in payload:
        view["payload"] = {key: value for key, value in payload.items() if key != "access_secret"}
    return view


def _isoformat(value: Any) -> str | None:
    """ISO-format a stored timestamp, tolerating legacy non-datetime values.

    ``_job_to_dict``/``_payment_to_dict`` feed the public job routes; a row
    whose timestamp column holds a raw string (a pre-normalization write)
    must degrade to the stored string rather than 500 the read (#1449).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


_LOOPBACK_HOSTS = {"localhost", "localhost.localdomain", "ip6-localhost"}

# Fields a provider may set on their own offer through POST /v1/market/offer.
# An allow-list, not a block-list: server-owned columns (block_*, tx_hash,
# avg_rating, rating_count, registered_at, updated_at) are filled only from
# verified chain anchors or server logic, and columns added later are safe
# by default.
_REGISTRATION_FIELDS = {
    "service_type",
    "model",
    "price",
    "price_unit",
    "offer_id",
    "endpoint",
    "public_endpoint",
    "health_url",
    "provider_address",
    "node_id",
    "gpu_name",
    "gpu_device",
    "gpu_uuid",
    "gpu_offer_id",
    "gpu_model",
    "gpu_memory_gb",
    "compute_capability",
    "description",
    "status",
    "disk_quota_mb",
}

# Which on-chain GPU registrations the default listing shows. The chain keeps a
# registration its registrant deactivated; only "active" ones are offered.
_GPU_LISTING_DEFAULT_STATUS = "active"

# An unconfirmed offer that just resolved to nothing stays unconfirmed for
# this long before another chain probe — bounds anchor RPCs per offer
# without ever hiding a late-arriving seal.
_ANCHOR_NEGATIVE_TTL_SECONDS = 120.0

# Hard cap on the shared anchor-negative map. Expired entries are dropped on
# every resolve pass; the cap bounds the burst between two passes, when many
# distinct signable registrations are probed inside one TTL window (#819).
_ANCHOR_NEGATIVES_MAX = 4096

# Health probes go to provider-registered URLs, so any wallet that can list a
# service could aim the market host at its own loopback, the LAN or the cloud
# metadata address (#819). Only hosts that resolve entirely to public addresses
# are probed. Same-host services listed with an http://localhost:<port> health
# URL need an explicit opt-in: comma-separated host:port pairs in this env var.
_HEALTH_ALLOWED_TARGETS_ENV = "MARKET_HEALTH_ALLOWED_TARGETS"
_HEALTH_REFUSED = {"healthy": False, "reason": "health_url target is not a public address"}


async def _check_health_url(url: str) -> None:
    """Raise ValueError unless *url* is http(s) and its host resolves only to
    public addresses (loopback, private, link-local, metadata and multicast are
    all refused), or is listed in ``MARKET_HEALTH_ALLOWED_TARGETS``.

    The check runs before the request and the client does not follow
    redirects, so a redirect cannot reach a non-public target either."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"scheme not allowed: {parsed.scheme or '(none)'}")
    host = parsed.hostname or ""
    if not host:
        raise ValueError("no host")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    allowed = {t.strip().lower() for t in os.environ.get(_HEALTH_ALLOWED_TARGETS_ENV, "").split(",") if t.strip()}
    if f"{host.lower()}:{port}" in allowed:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as e:
        raise ValueError(f"host does not resolve: {host}") from e
    if not infos:
        raise ValueError(f"host does not resolve: {host}")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise ValueError(f"{host} resolves to a non-public address: {addr}")


def _sanitize_endpoint(url: str | None) -> str | None:
    """Strip loopback/unspecified host addresses from serialized offer dicts.

    Local endpoints (``http://localhost:8110``, ``http://127.0.0.1:8110``)
    are internal routing data and leak topology through the public API.
    LAN addresses are operator-facing and stay visible.
    """
    if not url:
        return url
    host = urlparse(url).hostname or ""
    if host in _LOOPBACK_HOSTS or host in {"::1", "0.0.0.0"} or host.startswith("127."):
        return None
    return url


def _gpu_offer_to_service_dict(offer: dict[str, Any], chain_id: str | None, hub_rpc_url: str) -> dict[str, Any]:
    """Map a /rpc/gpus GPU registration onto the software-offer shape."""
    return {
        "plugin_id": offer.get("gpu_id", offer.get("id", "unknown")),
        "service_type": "gpu_market",
        "model": offer.get("model", "unknown"),
        # str(Decimal): these dicts go straight to HTTP responses — a bare
        # Decimal is float-cast by FastAPI's jsonable_encoder, losing
        # precision on a public price field (#1635).
        "price": str(Decimal(str(offer.get("price_per_hour")))),
        "price_unit": "per_hour",
        "offer_id": offer.get("gpu_id", "unknown"),
        "endpoint": None,
        "public_endpoint": None,
        "health_url": None,
        "provider_address": offer.get("provider", offer.get("miner_id", "")),
        "registered_by": offer.get("registered_by"),
        "node_id": offer.get("miner_id", "unknown"),
        "gpu_name": offer.get("model", "N/A"),
        "gpu_device": "0",
        "gpu_uuid": offer.get("uuid") or offer.get("hardware_uuid", "N/A"),
        "gpu_offer_id": offer.get("gpu_id", "N/A"),
        "gpu_model": offer.get("model", "N/A"),
        "gpu_memory_gb": offer.get("memory_gb"),
        "compute_capability": offer.get("compute_capability", ""),
        "description": offer.get("description", ""),
        "status": offer.get("status", "active"),
        "registered_at": offer.get("registered_at") or offer.get("created_at"),
        "updated_at": offer.get("updated_at"),
        "avg_rating": 0,
        "rating_count": 0,
        "chain_id": offer.get("chain_id", chain_id),
        "disk_quota_mb": offer.get("disk_quota_mb"),
        # Blockchain verification information
        "block_height": offer.get("block_height"),
        "block_hash": offer.get("block_hash"),
        "block_timestamp": offer.get("block_timestamp"),
        "block_proposer": offer.get("block_proposer"),
        "tx_hash": offer.get("tx_hash", ""),
        "confirmed": offer.get("block_height") is not None,
    }


def _local_offer_dict(s: "SoftwareService") -> dict[str, Any]:
    """Serialize a local SoftwareService row into the public offer shape."""
    return {
        "plugin_id": s.plugin_id,
        "service_type": s.service_type,
        "model": s.model,
        "price": str(s.price),
        "price_unit": s.price_unit,
        "offer_id": s.offer_id,
        "endpoint": _sanitize_endpoint(s.endpoint),
        "public_endpoint": s.public_endpoint,
        "health_url": _sanitize_endpoint(s.health_url),
        "provider_address": s.provider_address,
        "node_id": s.node_id,
        "gpu_name": s.gpu_name,
        "gpu_device": s.gpu_device,
        "gpu_uuid": s.gpu_uuid,
        "gpu_offer_id": s.gpu_offer_id,
        "gpu_model": s.gpu_model,
        "gpu_memory_gb": s.gpu_memory_gb,
        "compute_capability": s.compute_capability,
        "description": s.description,
        "status": s.status,
        "registered_at": s.registered_at.isoformat() if s.registered_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
        "avg_rating": s.avg_rating,
        "rating_count": s.rating_count,
        "disk_quota_mb": s.disk_quota_mb,
        # Blockchain verification information
        "block_height": s.block_height,
        "block_hash": s.block_hash,
        "block_timestamp": s.block_timestamp.isoformat() if s.block_timestamp else None,
        "block_proposer": s.block_proposer,
        "tx_hash": s.tx_hash,
        "confirmed": bool(s.block_height),  # Consider confirmed if it has block info
    }


# On-chain escrow states where funds are actually locked. Whitelist, not
# blacklist: created-but-unfunded, settlement_failed and terminal states
# must never satisfy an escrow proof (#1564). Shared by the pin-confirm
# flip and the sweeper's pending-payment adoption (#2348) so the two
# paths cannot drift apart.
ESCROW_LOCKED_STATES = frozenset({"funded", "locked", "job_started", "job_completed", "disputed", "resolved"})


def escrow_addresses_match(left: Any, right: Any) -> bool:
    """Best-effort address equality: canonical EIP-55 when both parse,
    case-insensitive string compare otherwise."""
    if not left or not right:
        return False
    try:
        return canonical_address(str(left)) == canonical_address(str(right))
    except _OPS_ERRORS:
        return str(left).strip().lower() == str(right).strip().lower()


async def offer_provider_address(session: Any, offer_id: Any) -> tuple[str | None, str]:
    """#4458/#4465: ``(provider_address, status)`` for the offer's authority row.

    ``MarketJob.provider_address`` is caller-writable at creation, so it
    cannot decide who a locked escrow settles to. When ``offer_id``
    resolves to exactly one local ``SoftwareService`` row (the same
    offer_id/plugin_id lookup ``_offer_price_floor`` uses), that row's
    ``provider_address`` is the authority.

    ``status`` distinguishes the outcomes callers must treat differently:

    - ``"resolved"`` — exactly one row matched; ``provider_address`` is its
      provider (``None`` when the row carries none).
    - ``"absent"`` — no row matched: a genuinely on-chain-only offer, where
      callers keep the job column per #4458.
    - ``"ambiguous"`` — more than one row matched the offer_id/plugin_id
      OR-query. #4465: a ``plugin_id`` equal to a victim ``offer_id`` makes
      the authority ambiguous — callers MUST fail closed, never fall back
      to the caller-writable job column.
    - ``"error"`` — the lookup itself failed; same fail-closed contract.
    """
    if not offer_id:
        return None, "absent"
    try:
        stmt = select(SoftwareService).where(
            (SoftwareService.offer_id == str(offer_id)) | (SoftwareService.plugin_id == str(offer_id))
        )
        services = (await session.execute(stmt)).scalars().all()
    except _OPS_ERRORS as e:
        logger.warning("Offer provider lookup failed for %s: %s", offer_id, e)
        return None, "error"
    if not services:
        return None, "absent"
    if len(services) != 1:
        return None, "ambiguous"
    return services[0].provider_address or None, "resolved"


def locked_escrow_matches(
    escrow: dict[str, Any],
    *,
    amount: Any,
    buyer_address: Any,
    provider_address: Any,
    provider_required: bool = False,
) -> bool:
    """Bool form of the market escrow proof, shared by every caller.

    ``escrow`` is the ``GET /rpc/escrow/{key}`` row; the checks mirror
    ``_require_locked_escrow``: locked-state whitelist, locked amount equal
    to the payment amount (skipped when the row carries no amount), and
    buyer/provider party binding where both sides name them. A mismatch
    denies (False) rather than raising, for read-only verify paths.

    #4458: ``provider_required`` makes an absent ``provider`` field a
    mismatch instead of a skip — callers pass it when the expected
    provider comes from the offer's ``SoftwareService`` row, where the
    lock MUST name the payee (an offer-bound lock with no provider is
    not a valid settlement target).
    """
    state = str(escrow.get("state") or "").lower()
    if state not in ESCROW_LOCKED_STATES:
        return False
    return escrow_binding_matches(
        escrow,
        amount=amount,
        buyer_address=buyer_address,
        provider_address=provider_address,
        provider_required=provider_required,
    )


def escrow_amount_matches(chain_amount: Any, expected_amount: Any) -> bool:
    """#5221: does the chain-reported escrow amount equal the payment
    amount? Compared in compute-units, never as decimals.

    The chain answers ``str(units_to_ait(amount))`` at full precision
    while the market stores the amount at 8 decimals (Numeric(20, 8)) —
    exact-decimal equality only ever holds when the unit count is
    divisible by 9, so a legitimate payment like 1/3 AIT read as a
    foreign row: never released, never refunded. The units comparison is
    exact, not a tolerance: the 8-decimal rounding is off by at most 0.18
    units, so ``ait_to_units`` (HALF_UP) turns both sides back into their
    exact whole unit counts — and an escrow off by a single unit still
    mismatches, because both sides round-trip exactly.

    Unreadable input reads False — a binding is never proven on garbage —
    matching the fail-closed semantics of every caller."""
    from aitbc.utils.units import ait_to_units  # deferred — the module's import pattern

    try:
        locked = Decimal(str(chain_amount))
        expected = Decimal(str(expected_amount))
    except (ArithmeticError, ValueError):
        return False
    if not locked.is_finite() or not expected.is_finite():
        return False
    try:
        return ait_to_units(locked) == ait_to_units(expected)
    except (ArithmeticError, ValueError):
        return False


def escrow_binding_matches(
    escrow: dict[str, Any],
    *,
    amount: Any,
    buyer_address: Any,
    provider_address: Any,
    provider_required: bool = False,
) -> bool:
    """The state-independent half of the market escrow proof: locked amount
    equal to the payment amount (skipped when the row carries no amount),
    and buyer/provider party binding where both sides name them.

    #5076: the verdict-adoption path needs exactly this binding for escrow
    rows in a TERMINAL state — a pending/expired payment carries no prior
    proof at all, so the first binding must happen here, but the locked-state
    whitelist in ``locked_escrow_matches`` can never match a settled row.
    """
    raw_amount = escrow.get("amount")
    if raw_amount is not None and not escrow_amount_matches(raw_amount, amount):
        return False
    for field, expected_addr, required in (
        ("buyer", buyer_address, False),
        ("provider", provider_address, provider_required),
    ):
        actual = escrow.get(field)
        if required and not actual:
            return False
        if actual and expected_addr and not escrow_addresses_match(actual, expected_addr):
            return False
    return True


async def active_rental_token_covers(session: Any, job_id: str) -> bool:
    """#2348: does an active IpfsRentalToken own this job's escrow?

    ``market provider-pin`` registers a token keyed by the market job id;
    the IpfsRentalSweeper then settles the same on-chain escrow at token
    expiry (release to provider, or refund when flagged). While that token
    is active the job sweeper must not expire-refund the job's payment —
    the token rail owns the settlement. Shared by MarketJobSweeper and the
    lazy access-token expiry so both apply the same coverage rule.

    #2491: an active token row alone is not coverage — anyone holding the
    market API key could register one against a victim ``rental_id`` and
    suppress the buyer's refund while the token rail released the escrow.
    Coverage now also requires the job's provider-signed pin proof
    (``payload.provider_confirmed``, written only by the #1922 attestation
    gate), so the refund exemption depends on verified delivery, not on the
    mere existence of a token.
    """
    stmt = (
        select(col(IpfsRentalToken.access_key))
        .where(
            or_(
                col(IpfsRentalToken.rental_id) == job_id,
                col(IpfsRentalToken.escrow_contract_id) == job_id,
            ),
            # #5080: coverage holds until the settlement has landed or been
            # given up — not merely while the token reads active. The rental
            # sweeper flips the token to expired before the settle call, so
            # one failed settle (node unreachable, 425 not-sealed) would
            # otherwise lapse the exemption on the spot and the job sweeper
            # would refund the buyer out from under a settlement the rental
            # rail is still retrying. An expired token with no settlement
            # hash is exactly the sweeper's retry scan set; terminal rows
            # (released/refunded with a hash, settlement_failed) never cover.
            or_(
                col(IpfsRentalToken.status) == "active",
                and_(
                    col(IpfsRentalToken.status) == "expired",
                    col(IpfsRentalToken.tx_hash).is_(None),
                ),
            ),
        )
        .limit(1)
    )
    if (await session.execute(stmt)).scalar_one_or_none() is None:
        return False
    job = await session.get(MarketJob, job_id)
    return bool(job is not None and (job.payload or {}).get("provider_confirmed"))


def resolve_escrow_key(job: MarketJob) -> str:
    """#2851: the on-chain escrow path key for a market job.

    ``payload["escrow_job_id"]`` (#2737) declares an alias when the escrow
    was locked under a different id (coordinator-rail host payments, ``ai
    submit`` tokens); every settlement read/write must use the same key the
    escrow was verified under — keying on ``job.id`` strands alias escrows.
    """
    return str((job.payload or {}).get("escrow_job_id") or job.id)


async def escrow_key_claimed_by_job(session: AsyncSession, job: MarketJob, escrow_key: str) -> bool:
    """#2325/#2851: session-param form of the exclusive-claim check.

    Identical rule to the settlement mixin's ``_escrow_key_claimed_by_this_job``
    — among active claimants the earliest-created job wins an escrow key —
    shared so the sweeper's settle paths enforce the same binding.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    stmt = (
        select(col(MarketJob.id))
        .where(
            col(MarketJob.state).in_(_ACCESS_TOKEN_ACTIVE_STATES),
            or_(col(MarketJob.expires_at).is_(None), col(MarketJob.expires_at) > now),
            or_(col(MarketJob.payment_amount).is_(None), col(MarketJob.payment_amount) > 0),
            or_(
                col(MarketJob.id) == escrow_key,
                col(MarketJob.payload)["escrow_job_id"].as_string() == escrow_key,
            ),
        )
        .order_by(col(MarketJob.created_at), col(MarketJob.id))
        .limit(1)
    )
    earliest = (await session.execute(stmt)).scalar_one_or_none()
    return earliest == job.id


async def alias_lock_binds_market_job(rpc_client: Any, escrow: dict, job: MarketJob) -> bool:
    """#2326/#2851: rpc-param form of the alias lock-binding check.

    The escrow's signed ESCROW_LOCK tx must name this market job — without
    it an ``escrow_job_id`` alias is an unverified caller claim. Escrows
    locked before ``market_job_id`` existed carry no binding and fail
    closed.
    """
    from ...config import settings

    lock_tx_hash = escrow.get("lock_tx_hash")
    if not lock_tx_hash:
        return False
    try:
        from aitbc.utils.chain_id import resolve_chain_id

        chain_id = settings.default_chain_id or resolve_chain_id()
        tx = await rpc_client.get_transaction(str(lock_tx_hash), chain_id=chain_id)
    # unverifiable binding must deny, not 500
    except Exception as e:  # noqa: BLE001
        logger.warning("Alias escrow lock lookup failed for job %s: %s", job.id, e)
        return False
    payload = (tx or {}).get("payload") or {}
    return payload.get("market_job_id") == job.id


# Cross-host clock skew the temporal ownership proof tolerates. The market
# service and the chain node usually share a host (zero skew); fleet NTP
# keeps the rest within seconds. 120s covers outliers without meaningfully
# widening the copy-after-seal window — the attacks this defends against
# copy escrows minutes to days after the lock.
DIRECT_LOCK_TIME_SKEW_SECONDS = 120


async def direct_lock_ownership_proven(rpc_client: Any, escrow: dict, job: MarketJob) -> bool:
    """#5165: ownership proof for a DIRECT-keyed escrow (key == job.id).

    The direct key is caller-chosen at ``POST /v1/market/jobs``, so a job
    can wear the key of any escrow visible on chain, and every compared
    field (amount, buyer, provider) is caller-supplied — self-consistent
    forgery (#2325's own docstring names this). What cannot be forged:

    1. **The signed binding.** A lock whose payload carries
       ``market_job_id`` is chain evidence: naming THIS job proves
       ownership; naming a DIFFERENT one disproves it outright — the
       escrow belongs to that other job whatever the timing says.
    2. **Temporal ordering, for locks too old to carry the binding.** An
       honest direct lock is keyed by the job id, so the job necessarily
       exists before the lock seals — the buyer needs the id to key the
       lock. A copy attack creates the job after seeing the escrow, i.e.
       after the lock. The comparison anchors on the sealing block's
       consensus timestamp (proposer-written, neither the locker's
       client-supplied tx fields nor a rebuilding node's row write times
       can rewrite it) against the job's server-side ``created_at`` (the
       creation route allowlist strips caller-supplied timestamps), with
       ``DIRECT_LOCK_TIME_SKEW_SECONDS`` for cross-host clock skew.

    The residual, documented honestly: a determined attacker who watches
    the mempool can create the job in the seconds before the victim's
    lock seals, and the escrow's own provider may know the key early —
    temporal ordering reduces the attack to that race rather than
    eliminating it. Every unreadable step (no lock hash, tx or block
    fetch failure, missing timestamps) fails closed: ownership unproven.
    """
    from ...config import settings

    lock_tx_hash = escrow.get("lock_tx_hash")
    if not lock_tx_hash:
        logger.warning("Direct-lock proof for job %s: escrow carries no lock_tx_hash", job.id)
        return False
    try:
        from aitbc.utils.chain_id import resolve_chain_id

        chain_id = settings.default_chain_id or resolve_chain_id()
        tx = await rpc_client.get_transaction(str(lock_tx_hash), chain_id=chain_id)
    # undecidable must deny, not 500
    except Exception as e:  # noqa: BLE001
        logger.warning("Direct-lock proof for job %s: lock tx read failed: %s", job.id, e)
        return False
    if not tx:
        logger.warning("Direct-lock proof for job %s: lock tx not readable", job.id)
        return False
    binding = (tx.get("payload") or {}).get("market_job_id") or None
    if binding is not None:
        if binding != job.id:
            logger.warning(
                "Direct-lock proof for job %s: the signed ESCROW_LOCK names %s — proven foreign",
                job.id,
                binding,
            )
            return False
        return True
    height = tx.get("block_height")
    if not isinstance(height, int) or isinstance(height, bool):
        logger.warning("Direct-lock proof for job %s: lock tx carries no seal height", job.id)
        return False
    return await _direct_lock_temporal_proven(rpc_client, job, height, chain_id)


async def _direct_lock_temporal_proven(rpc_client: Any, job: MarketJob, height: int, chain_id: Any) -> bool:
    """The bindingless legacy leg: the job must predate the lock's seal.

    Split from ``direct_lock_ownership_proven`` for the complexity ratchet —
    the comparisons, log shapes, and fail-closed posture are identical to
    the inline form."""
    try:
        block_ts = await rpc_client.get_block_timestamp(height, chain_id=chain_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("Direct-lock proof for job %s: block read failed: %s", job.id, e)
        return False
    if block_ts is None:
        logger.warning("Direct-lock proof for job %s: seal block time unreadable", job.id)
        return False
    if not isinstance(block_ts, (int, float)) or isinstance(block_ts, bool):
        logger.warning("Direct-lock proof for job %s: seal block time is not numeric", job.id)
        return False
    # created_at is non-nullable with a default factory — the type system
    # already guarantees it. It is naive-UTC (the model writes
    # datetime.now(UTC) stripped) — .timestamp() on a naive datetime reads
    # it as host-local, mis-aging the comparison by the host offset. Pin
    # the domain explicitly.
    created = job.created_at
    job_ts = created.replace(tzinfo=UTC).timestamp()
    proven = job_ts <= block_ts + DIRECT_LOCK_TIME_SKEW_SECONDS
    if not proven:
        logger.warning(
            "Direct-lock proof for job %s: job created %ss after the lock sealed — the copy-attack shape",
            job.id,
            int(job_ts - block_ts),
        )
    return proven


class AccessKeyConflict(ValueError):
    """#2607: a second job tried to claim an access_key already in use."""


class ShopTokenOfferUnresolvable(ValueError):
    """#4450: a shop-gate token registration whose offer resolves no
    ``SoftwareService`` row — verify would answer ``provider_address``/
    ``service_type``/``model`` as None and the gate 403s the provider call
    after the buyer's escrow locked. Refused at registration instead."""


class JobProviderBindingError(ValueError):
    """#4458: a token job's provider_address must equal the offer's provider."""


class DisputeAlreadyResolvedError(ValueError):
    """#5182: a re-resolution attempt on an already-resolved dispute —
    distinct from a validation error so the route can answer 409 instead
    of the generic 404 mapping."""
