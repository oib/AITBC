"""HTTP client wrapper for AITBC CLI.

Re-exports the canonical ``AITBCHTTPClient`` and ``NetworkError`` from
``aitbc.network`` (consolidated in v0.10.4).  Keeps CLI-specific
``get_logger`` and ``KEYSTORE_DIR`` for backward compatibility with
the ~50 CLI command files that import from this module.

Also hosts the shared base-URL and credential helpers the command modules
use, so the ``coordinator_api_url`` conventions stay in one place (GAP-22).
"""

import re
from typing import Any, cast
from urllib.parse import urlparse
# re-export

from aitbc.aitbc_logging import get_logger  # noqa: F401

# re-export
from aitbc.exceptions import NetworkError  # noqa: F401

# re-export
from aitbc.network.client import AITBCHTTPClient  # noqa: F401

# re-export
from aitbc.network.json_types import JSONResponse  # noqa: F401

# Constants
KEYSTORE_DIR = "/var/lib/aitbc/keystore"


def looks_like_jwt(token: str) -> bool:
    """A JWT is three base64url segments separated by dots."""
    return token.startswith("ey") and token.count(".") == 2


def service_root_url(url: str | None, default: str = "") -> str:
    """Return a service root URL without a trailing ``/`` or ``/v1``.

    Most coordinator call sites carry absolute ``/v1/...`` (or
    ``/api/v1/...``) paths themselves, so a configured
    ``coordinator_api_url`` that already ends in ``/v1`` (e.g.
    ``https://<hub>/c/v1``) must not produce doubled ``/v1/v1/...``
    paths. Mount prefixes such as ``/c`` or ``/agent`` are preserved —
    only a single trailing ``/v1`` segment is stripped.
    """
    base = (url or "").rstrip("/") or default
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def normalize_base_url(url: str | None, default: str = "") -> str:
    """Return a versioned API base URL that always ends in ``/v1``.

    The counterpart of :func:`service_root_url` for call sites that carry
    paths relative to the version root (e.g. ``/reputation/...``): a
    configured service root and an already-versioned value normalize to
    the same ``<root>/v1`` base.
    """
    return f"{service_root_url(url, default)}/v1"


def loopback_service_hint(url: str | None, service: str) -> str:
    """Trailing hint when a service URL still points at loopback (CLI-LOOPBACK-1).

    On customer nodes ``localhost:<svc-port>`` is the wrong target — the
    service runs on the shop/hub host — so a refused loopback connection
    should name the fix rather than print a bare network error. Returns ""
    for non-loopback URLs.
    """
    host = urlparse(str(url or "")).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1", ""):
        return ""
    return (
        f" — {service} URL is loopback ({url}); this host does not run it. "
        "Set the service URL in config/env to a reachable host."
    )


def origin_base_url(url: str | None, default: str = "") -> str:
    """Reduce a URL to ``scheme://host[:port]``, dropping any path.

    For configured values that already carry a mounted API prefix — e.g.
    ``agent_coordinator_url`` resolves to ``https://<hub>/api/v1/agent`` —
    while the call sites carry absolute paths such as ``/v1/...`` or
    ``/api/v1/agent/...`` themselves, so keeping the prefix would double it.
    """
    raw = str(url or "") or default
    parsed = urlparse(raw)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return raw.rstrip("/")


def _credential_slots(credential: str) -> list[str]:
    return [credential] if credential == "client" else [credential, "client"]


def _rejects_miner_jwt(token: str | None, credential: str) -> bool:
    """Whether ``token`` is a JWT that cannot satisfy miner-tier auth."""
    if credential != "miner" or not token or not looks_like_jwt(token):
        return False
    # The storage slot is only a name. A wallet-login JWT stored in the miner
    # slot still carries the server-minted role (normally client) and
    # require_miner rejects it exactly; treating it as the miner credential
    # also suppresses the service API key that would work. Non-JWT values are
    # opaque API keys and remain eligible (#4600).
    from ..auth import jwt_claims  # late import: auth imports ..utils

    return (jwt_claims(token) or {}).get("role") != "miner"


def _stored_auth_token(manager: Any, credential: str, warn_within_seconds: float | None) -> str | None:
    """Resolve the stored credential, including wallet-JWT renewal (#4508)."""
    if credential == "admin":
        # May raise ExpiredAdminToken — callers surface it as a re-auth hint.
        return cast(str | None, manager.get_admin_token(warn_within_seconds=warn_within_seconds))

    token: str | None = None
    slot = credential
    for candidate_slot in _credential_slots(credential):
        candidate = manager.get_credential(candidate_slot, quiet=True)
        if candidate and not _rejects_miner_jwt(candidate, credential):
            token = candidate
            slot = candidate_slot
            break
    if not token:
        return None

    # #4508: an expired wallet-derived JWT renews itself silently — the wallet
    # is the root credential, the token only a 24h cache of it. Without this
    # every coordinator call (the escrow-refund money path included) degraded
    # into a bare 401 one day after login and buyer money read as trapped.
    # Renewal uses the slot the token was read from — its metadata drives the
    # re-login.
    from ..auth.relogin import renew_if_expired  # late import: auth imports ..utils

    token = renew_if_expired(manager, token, slot)
    # Renewal is wallet-login based; until the coordinator can mint miner
    # roles that flow can downgrade an expired miner JWT back to client. Never
    # send the downgraded token as a miner credential.
    if token and _rejects_miner_jwt(token, credential):
        return None
    return token


def auth_client_kwargs(
    explicit_key: str | None = None,
    config_key: str | None = None,
    *,
    credential: str = "client",
    use_store: bool = True,
    warn_within_seconds: float | None = None,
) -> dict[str, Any]:
    """Return ``AITBCHTTPClient`` kwargs carrying the best available credential.

    Precedence: the explicit ``--api-key`` value, then the ``auth login``
    credential store (the named slot, falling back to ``client``, or the
    ``admin``-aware lookup when ``credential="admin"``), then the local miner
    service key for ``credential="miner"``, then the configured API key. A
    JWT-shaped token goes in ``Authorization: Bearer``; anything else is sent
    via the client's ``api_key`` kwarg (``X-API-Key``). Returns
    ``{}`` when no credential exists.

    ``warn_within_seconds`` opts into the near-expiry refresh warning (#2140):
    when the resolved JWT's ``exp`` falls inside the window, a once-per-token
    warning points at ``aitbc auth login`` before the credential dies.
    """
    token = explicit_key
    if not token and use_store:
        from ..auth import AuthManager  # late import: auth imports ..utils

        token = _stored_auth_token(AuthManager(), credential, warn_within_seconds)
    if not token and credential == "miner":
        # Miner writes are service-authenticated on the fleet. On a miner/shop
        # host the canonical credential is already provisioned in the miner
        # env/unit; use it before the generic CLI key so a mistaken client JWT
        # login is not the only credential the command can find (#4600).
        from .miner_env import miner_api_key

        token = miner_api_key()
    if not token:
        token = config_key
    if not token:
        return {}
    if warn_within_seconds is not None and looks_like_jwt(token):
        from ..auth import _warn_near_expiry_once  # late import: auth imports ..utils

        _warn_near_expiry_once(token, warn_within_seconds)
    if looks_like_jwt(token):
        return {"headers": {"Authorization": f"Bearer {token}"}}
    return {"api_key": token}


def auth_headers(
    explicit_key: str | None = None,
    config_key: str | None = None,
    *,
    credential: str = "client",
    use_store: bool = True,
) -> dict[str, str]:
    """Header-dict form of :func:`auth_client_kwargs` for raw httpx/requests callers."""
    kwargs = auth_client_kwargs(explicit_key, config_key, credential=credential, use_store=use_store)
    headers = dict(kwargs.get("headers") or {})
    if kwargs.get("api_key"):
        headers["X-API-Key"] = kwargs["api_key"]
    return headers


def _error_detail_messages(details: list[Any]) -> list[str]:
    """Flatten a coordinator ``error.details`` list into ``field: message`` strings."""
    msgs = []
    for d in details:
        if isinstance(d, dict) and d.get("message"):
            field = d.get("field")
            msgs.append(f"{field}: {d['message']}" if field and field != "body" else str(d["message"]))
        elif isinstance(d, str):
            msgs.append(d)
    return msgs


def _detail_from_body(body: dict[str, Any]) -> str | None:
    """Pull a human-readable error string out of a decoded response body."""
    detail = body.get("detail")
    if isinstance(detail, str) and detail:
        return detail
    # FastAPI validation errors: [{"loc": [...], "msg": "..."}]
    if isinstance(detail, list) and detail:
        first = detail[0]
        if isinstance(first, dict) and first.get("msg"):
            loc = ".".join(str(p) for p in first.get("loc", []) if p not in ("body",))
            return f"{loc}: {first['msg']}" if loc else str(first["msg"])
    # Coordinator error envelope:
    # {"error": {"code": ..., "message": ..., "details": [{"field","message"}]}}
    err = body.get("error")
    if isinstance(err, dict):
        details = err.get("details")
        if isinstance(details, list) and details:
            msgs = _error_detail_messages(details)
            if msgs:
                return "; ".join(msgs)
        msg = err.get("message")
        if isinstance(msg, str) and msg:
            return msg
    elif isinstance(err, str) and err:
        return err
    return None


def http_response_status(exc: BaseException) -> int | None:
    """Return the HTTP status code inside a wrapped error, or None.

    Distinguishes "the server answered" (any status) from "unreachable"
    (DNS/TCP/TLS/timeout — no response object in the chain), so callers can
    reserve simulated fallbacks for genuine outages rather than masking
    4xx/5xx answers with fabricated data.
    """
    seen: BaseException | None = exc
    while seen is not None:
        response = getattr(seen, "response", None)
        if response is not None:
            return int(response.status_code)
        seen = seen.__cause__ or seen.__context__
    return None


def server_answered_status(exc: BaseException) -> int | None:
    """HTTP status the server returned inside ``exc``, or None on transport failure.

    ``http_response_status`` recovers the code when the wrapped error chain
    still carries the response object (4xx re-raise path). A 5xx that
    exhausted retries surfaces only as ``RetryError`` — the response is
    dropped and the last error survives solely as message text
    ("500 Server Error: … for url: …"), so fall back to matching that
    shape. Connection refused/DNS/timeout never match.
    """
    code = http_response_status(exc)
    if code is not None:
        return code
    match = re.search(r"\b([45]\d{2}) (?:Client|Server) Error\b", str(exc))
    return int(match.group(1)) if match else None


def http_error_detail(exc: BaseException) -> str | None:
    """Extract the FastAPI ``detail`` message from a wrapped HTTP error.

    ``AITBCHTTPClient`` wraps ``requests.HTTPError`` in ``NetworkError``; the
    original response (with the node's ``{"detail": ...}`` body) stays
    reachable through the exception chain. Returns None when no response or
    detail is available.
    """
    seen: BaseException | None = exc
    while seen is not None:
        response = getattr(seen, "response", None)
        if response is not None:
            try:
                body = response.json()
            except (RecursionError, ValueError, TypeError):
                return None
            if isinstance(body, dict):
                return _detail_from_body(body)
            return None
        seen = seen.__cause__ or seen.__context__
    return None


RETIRED_SURFACE_MESSAGE = (
    "retired since block version 9: protocol-escrow transfers cannot seal unsigned "
    "— see docs/design/v9-unsigned-protocol-transfers.md"
)


def retired_surface_message(exc: BaseException) -> str | None:
    """Clear message when ``exc`` is a 410 from a BNT-2-retired surface, else None.

    The node's 410 detail already explains the retirement; fall back to a
    fixed string when the body carries none. Only 410 maps here — every
    other error must flow to the caller unchanged.
    """
    if http_response_status(exc) != 410:
        return None
    return http_error_detail(exc) or RETIRED_SURFACE_MESSAGE
