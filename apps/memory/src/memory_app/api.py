"""Memory service REST API."""

from __future__ import annotations

import base64
import hmac
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from aitbc.rate_limiting import get_rate_limiter, rate_limit, rate_limiting_enabled

from .config import settings
from .service import BlobPermissionError, BlobTooLargeError, MemoryStore, StoreFullError

router = APIRouter(tags=["memory"])
store = MemoryStore()


# AUDIT-MM-OWNER-MAP-ENTRIES-UNVALIDATED-1 (#4082): the map used to be
# re-parsed per request and every bad shape degraded to ``{}`` — an empty
# owner let the caller name any owner, an empty key matched a request with
# no X-API-Key header, and malformed JSON looked like "no keys" (open under
# MEMORY_OPEN_MODE) while the startup log blamed missing configuration.
# The map is now validated once, cached per raw value, and a bad shape
# raises — startup refuses to boot and the request path fails closed.
_owner_map_cache: tuple[str | None, dict[str, str]] | None = None


def _parse_key_owner_map(raw: str | None) -> dict[str, str]:
    """Parse and validate MEMORY_API_KEY_OWNERS (JSON ``{"<key>": "<owner>"}``).

    Raises ValueError on any malformed shape: non-JSON, non-object, or an
    entry whose key or owner is not a non-empty string.
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        raise ValueError("MEMORY_API_KEY_OWNERS is not valid JSON") from e
    if not isinstance(parsed, dict):
        raise ValueError("MEMORY_API_KEY_OWNERS must be a JSON object")
    owners: dict[str, str] = {}
    for key, owner in parsed.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("MEMORY_API_KEY_OWNERS keys must be non-empty strings")
        # #4083: keys are compared against the X-API-Key header — a
        # non-ASCII key can never match (header bytes decode latin-1 and
        # re-encode differently), so it is a config bug, not a credential.
        if not key.isascii():
            raise ValueError(f"MEMORY_API_KEY_OWNERS key {key!r} must be ASCII")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError(f"MEMORY_API_KEY_OWNERS owner for key {key!r} must be a non-empty string")
        owners[key] = owner
    return owners


def validate_auth_settings() -> None:
    """Startup validation for all key material (#4082, #4083).

    Raises ValueError on any unusable shape: a malformed owner map, or a
    shared key that is empty or non-ASCII (it could never match a header).
    """
    _key_owner_map()
    key = settings.memory_api_key
    if key is not None and (not key.strip() or not key.isascii()):
        raise ValueError("MEMORY_API_KEY must be a non-empty ASCII string")


# #4083: failed authentications used to bypass every limiter — the
# rate_limit decorator wraps the handler, which a dependency exception
# never reaches, so 401 floods (and the 500s non-ASCII keys caused) were
# unthrottled. Failures are counted per client here, ahead of the handler
# limiter; past the bucket the answer is 429.
_AUTH_FAIL_RATE = 20
_AUTH_FAIL_PER = 60
_AUTH_FAIL_LIMITER = get_rate_limiter("memory_auth_failures", rate=_AUTH_FAIL_RATE, per=_AUTH_FAIL_PER)


def _auth_client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _key_owner_map() -> dict[str, str]:
    """Validated owner map, parsed once per distinct raw config value."""
    global _owner_map_cache
    raw = settings.memory_api_key_owners
    if _owner_map_cache is None or _owner_map_cache[0] != raw:
        _owner_map_cache = (raw, _parse_key_owner_map(raw))
    return _owner_map_cache[1]


def _auth_configured() -> bool:
    """True when any key material is configured (shared key or owner map)."""
    return bool(settings.memory_api_key or _key_owner_map())


async def require_api_key(request: Request) -> str | None:
    """Shared-secret gate (#1682) returning the authenticated owner identity.

    Constant-time compare, same pattern as the hermes /run credential.
    Returns ``None`` only in explicit open mode (#3029: no key material
    configured AND ``MEMORY_OPEN_MODE=true``) — the per-blob owner checks
    still apply, self-asserted as before. With MEMORY_API_KEY set, every
    caller authenticates as the single tenant ``"shared"``; with
    MEMORY_API_KEY_OWNERS entries, the presented key binds the caller to
    that entry's owner (#2801). Either way the caller-supplied owner is
    ignored once authenticated — cross-tenant read/delete is impossible.
    """
    try:
        owners = _key_owner_map()
    except ValueError as e:
        # Startup validation (#4082) refuses a malformed map, so reaching
        # this means the process is running misconfigured anyway — fail
        # closed rather than degrading to open mode.
        logging.getLogger(__name__).error("%s", e)
        raise HTTPException(status_code=503, detail="memory auth is misconfigured") from e
    if not settings.memory_api_key and not owners:
        # #3029: open mode is no longer the silent default — it requires
        # the explicit MEMORY_OPEN_MODE opt-in. Unconfigured + not opted
        # in fails closed: no credential can ever satisfy the gate, so
        # this is a server-side 503, not a 401.
        if not settings.memory_open_mode:
            raise HTTPException(
                status_code=503,
                detail="memory service has no auth configured and MEMORY_OPEN_MODE is not set",
            )
        return None

    token = request.headers.get("x-api-key", "")
    # #4083: compare encoded bytes — hmac.compare_digest on str raises
    # TypeError for non-ASCII input, turning every bad key into a 500.
    # UTF-8 bytes can never equal an ASCII-validated configured key, so a
    # non-ASCII token simply fails to 401.
    token_bytes = token.encode("utf-8", "surrogateescape")
    if settings.memory_api_key and hmac.compare_digest(token_bytes, settings.memory_api_key.encode("utf-8")):
        return "shared"
    for key, owner in owners.items():
        if hmac.compare_digest(token_bytes, key.encode("utf-8")):
            return owner
    if rate_limiting_enabled() and not _AUTH_FAIL_LIMITER.is_allowed(f"authfail:{_auth_client_key(request)}"):
        raise HTTPException(
            status_code=429,
            detail="too many failed authentication attempts",
            headers={"Retry-After": str(_AUTH_FAIL_PER)},
        )
    raise HTTPException(status_code=401, detail="invalid or missing api key")


def _optional_identity(request: Request) -> str | None:
    """Authenticated owner for detail-bearing endpoints, or None (#4081).

    Never raises: /health must stay up for probes even when auth is
    misconfigured or the caller presents no/bad key — it just answers
    status-only. Uses the same byte-compare as ``require_api_key`` and
    deliberately does not consume the auth-failure limiter.
    """
    try:
        token_bytes = request.headers.get("x-api-key", "").encode("utf-8", "surrogateescape")
        if settings.memory_api_key and hmac.compare_digest(token_bytes, settings.memory_api_key.encode("utf-8")):
            return "shared"
        for key, owner in _key_owner_map().items():
            if hmac.compare_digest(token_bytes, key.encode("utf-8")):
                return owner
    except (TypeError, ValueError):
        # Malformed owner map or non-ASCII token bytes — status-only.
        return None
    return None


class StoreRequest(BaseModel):
    """Payload for storing a blob."""

    # #2910: owner/tags are heap-resident metadata — bound both.
    # #2911: owner keys the caller-namespace eviction domain — empty would
    # be an anonymous tenant that can never evict its own records.
    owner: str = Field(min_length=1, max_length=256)
    data: str  # base64-encoded bytes
    tags: dict[str, Any] = {}


class StoreResponse(BaseModel):
    """Response after storing a blob."""

    content_address: str
    owner: str
    size: int
    tags: dict[str, Any]
    created_at: str
    # #4085: the record's expiry under the service TTL (None when TTL is
    # disabled) — callers see the lifetime they were admitted under.
    expires_at: str | None = None


class RetrieveResponse(BaseModel):
    """Response when retrieving a blob."""

    content_address: str
    owner: str
    size: int
    data: str  # base64-encoded bytes
    tags: dict[str, Any]
    created_at: str
    expires_at: str | None = None


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    """Service health check.

    #4081: live global blob/byte counts are store-fill disclosure — an
    unauthenticated caller gets status only. An authenticated caller
    gets the full payload.
    """
    if _optional_identity(request) is not None:
        return store.health()
    return {"status": "healthy"}


@router.post("/store", response_model=StoreResponse, status_code=201)
@rate_limit(rate=100, per=60)
async def store_blob(request: Request, body: StoreRequest, identity: str | None = Depends(require_api_key)) -> dict[str, Any]:
    """Store a content-addressed blob."""
    owner = identity if identity is not None else body.owner

    # Reject on the encoded length before decoding so an oversize body never
    # materialises as bytes (base64 inflates by ~4/3 plus padding).
    if len(body.data) > (settings.memory_max_blob_bytes * 4) // 3 + 4:
        raise HTTPException(status_code=413, detail=f"blob exceeds the {settings.memory_max_blob_bytes}-byte cap")
    # #2910: tags serialize into heap verbatim — cap them like the blob.
    if len(json.dumps(body.tags, default=str).encode()) > settings.memory_max_metadata_bytes:
        raise HTTPException(status_code=413, detail=f"tags exceed the {settings.memory_max_metadata_bytes}-byte metadata cap")
    try:
        # #4084: strict decode — non-strict b64decode silently discards every
        # character outside the standard alphabet, so 'SG*Vs$bG8=' stored the
        # same bytes as 'SGVsbG8=' and '----' stored 3 garbage bytes. Standard
        # alphabet only (url-safe '-''_' rejected too); binascii.Error is a
        # ValueError and lands on the 400 below.
        data = base64.b64decode(body.data, validate=True)
        blob = store.store_blob(owner, data, body.tags)
        return {
            "content_address": blob.content_address,
            "owner": blob.owner,
            "size": blob.size,
            "tags": blob.tags,
            "created_at": blob.created_at.isoformat(),
            "expires_at": blob.expires_at.isoformat() if blob.expires_at else None,
        }
    except BlobTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except StoreFullError as e:
        logging.getLogger(__name__).warning("memory store full: %s", e)
        # #4080: the detail names which bound refused — global store or
        # the caller's own quota — so a 507 is diagnosable per tenant.
        raise HTTPException(status_code=507, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/retrieve/{content_address}", response_model=RetrieveResponse)
@rate_limit(rate=200, per=60)
async def retrieve_blob(
    request: Request,
    content_address: str,
    owner: str = Query(..., min_length=1, description="Owner identity; must match a storing owner"),
    identity: str | None = Depends(require_api_key),
) -> dict[str, Any]:
    """Retrieve a blob by content address.

    ``owner`` is required (#1682): the route previously ignored ownership
    entirely, so any caller who learned a cid could read the blob. Every
    tenant that stored the content is recorded as an owner, so idempotent
    re-stores by a second tenant do not lock that tenant out. When key
    auth is configured the authenticated identity overrides ``owner``
    (#2801) — the caller cannot assert another tenant's name.
    """
    try:
        data, blob = store.retrieve_blob(content_address, identity if identity is not None else owner)
        return {
            "content_address": blob.content_address,
            "owner": blob.owner,
            "size": blob.size,
            "data": base64.b64encode(data).decode("ascii"),
            "tags": blob.tags,
            "created_at": blob.created_at.isoformat(),
            "expires_at": blob.expires_at.isoformat() if blob.expires_at else None,
        }
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except BlobPermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.delete("/blobs/{content_address}", status_code=204)
@rate_limit(rate=100, per=60)
async def delete_blob(
    request: Request,
    content_address: str,
    owner: str = Query(..., min_length=1, description="Owner identity; must match a storing owner"),
    identity: str | None = Depends(require_api_key),
) -> None:
    """Delete a blob. Only an owner of the blob may delete it (#1682).

    Authenticated callers are bound to their key's owner identity (#2801).
    """
    try:
        store.delete_blob(content_address, identity if identity is not None else owner)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except BlobPermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
