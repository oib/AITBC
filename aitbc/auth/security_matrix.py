"""
Route security matrix — defines auth requirements for all routes.

Extracted from ``apps/coordinator-api/src/app/auth/security_matrix.py``.
Services can use this directly or define their own matrix.
"""

from __future__ import annotations

import fnmatch
from enum import Enum


class AuthLevel(Enum):
    """Authentication levels."""

    NONE = "none"  # No authentication required
    ANY = "any"  # Any valid JWT token
    ADMIN = "admin"  # Admin role required
    CLIENT = "client"  # Client role required
    MINER = "miner"  # Miner role required
    ADMIN_OR_CLIENT = "admin_or_client"  # Admin or client role
    DENY = "deny"  # Default-deny for unregistered routes


# Default route security matrix (coordinator-api routes).
# Services can override with their own matrix by passing it to get_auth_level.
# Patterns are Unix-shell style wildcards (``*`` matches any path segment).
# More specific patterns should be listed before broader wildcard patterns.
ROUTE_SECURITY_MATRIX: dict[str, AuthLevel] = {
    # Public infrastructure routes
    "/health": AuthLevel.NONE,
    # The probe paths coordinator-api actually serves. Until 2026-09-24 these read
    # "/v1/health/live" and "/v1/health/ready", alongside a "/v1/health" -- three
    # paths no service has ever served. The two the app does serve had no entry, so
    # they fell through to deny-by-default and answered 401 to every caller, probe
    # or not. Same "/v1" drift that tests/unit/test_v2399_health_gate_paths.py
    # records for the scripts and runbooks; it outlived that cleanup in here.
    # Pinned by tests/security/test_security_matrix_matches_routes.py.
    "/health/live": AuthLevel.NONE,
    "/health/ready": AuthLevel.NONE,
    "/docs": AuthLevel.NONE,
    "/openapi.json": AuthLevel.NONE,
    "/redoc": AuthLevel.NONE,
    "/v1/status": AuthLevel.NONE,
    "/v1/sync-status": AuthLevel.NONE,
    # Prometheus scrape endpoint — metadata-only counters (ESCROW-RELAY-OBS-1
    # ruling on #474): label keys are relay+result only, and the endpoint is
    # loopback-scoped (nginx must not proxy it).
    "/prometheus": AuthLevel.NONE,
    # Same scrape-target family as /prometheus — the dashboard /metrics and
    # /rate-limit-metrics handlers were never registered and resolved to
    # DENY for every caller (#1073).
    "/metrics": AuthLevel.NONE,
    "/rate-limit-metrics": AuthLevel.NONE,
    # The ASGI mount redirects /prometheus to /prometheus/ — the wildcard
    # covers the canonical path the client actually lands on.
    "/prometheus/*": AuthLevel.NONE,
    # Public authentication routes
    "/v1/register": AuthLevel.NONE,
    "/v1/login": AuthLevel.NONE,
    "/v1/auth/nonce": AuthLevel.NONE,
    # Public read-only market data
    "/v1/exchange/rates": AuthLevel.NONE,
    "/v1/exchange/market-stats": AuthLevel.NONE,
    # Public blockchain explorer data
    "/v1/explorer/*": AuthLevel.NONE,
    # Media download is public (workers fetch by opaque token); upload is client-only.
    "/v1/media/download/*": AuthLevel.NONE,
    "/v1/media/upload": AuthLevel.ADMIN_OR_CLIENT,
    # D2: same wildcard gap as "/v1/payments" below -- "/v1/blocks/*" does not
    # match "/v1/blocks", so the block list fell through to deny-by-default even
    # though the endpoint is a normal client route. ADMIN_OR_CLIENT matches the
    # AdminOrClientDep used in client.py so the middleware and route agree.
    "/v1/blocks": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/blocks/*": AuthLevel.NONE,
    "/v1/transactions/*": AuthLevel.NONE,
    "/v1/accounts/*": AuthLevel.NONE,
    "/v1/validators": AuthLevel.NONE,
    "/v1/supply": AuthLevel.NONE,
    # Public market listings
    "/v1/market/offers": AuthLevel.NONE,
    "/v1/market/stats": AuthLevel.NONE,
    "/v1/market/plugins": AuthLevel.NONE,
    "/v1/market/gpu/list": AuthLevel.NONE,
    "/v1/market/orders": AuthLevel.NONE,
    "/v1/market/pricing/*": AuthLevel.NONE,
    "/v1/market/miner-offers": AuthLevel.NONE,
    # Provider-bond lifecycle
    "/v1/market/providers/*/bonds": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/bonds/challenge": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/eligibility": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/bonds/lock": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/bonds/release": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/bonds/slash": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/bonds/suspend": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/bonds/*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/offers": AuthLevel.NONE,
    # Admin routes
    "/v1/admin/*": AuthLevel.ADMIN,
    # Miner routes
    "/v1/agents/security/*": AuthLevel.ANY,
    "/v1/miners/*": AuthLevel.MINER,
    "/v1/market/gpu/register": AuthLevel.MINER,
    "/v1/market/native-energy/profile": AuthLevel.MINER,
    # Public reads: GET profile/{id} and GET floor share no path with a write
    # route, so they can stay NONE. GET /rate shares its path with the POST,
    # which is AdminDep since #2704 — the matrix is path-level only, so ANY is
    # the honest floor: middleware admits any authenticated role and the
    # route's AdminDep still rejects non-admin writes (#2740: MINER here made
    # every admin JWT 403 in middleware before the handler ran).
    "/v1/market/native-energy/profile/*": AuthLevel.NONE,
    "/v1/market/native-energy/floor": AuthLevel.NONE,
    "/v1/market/native-energy/rate": AuthLevel.ANY,
    "/v1/market/gpu/sell": AuthLevel.MINER,
    # #3018: release and confirm each serve THREE principals — release admits
    # admin OR the GPU owner (miner) OR the booking client; confirm is the
    # client ACK (client_id must equal the caller sub, admin bypass). MINER
    # here made the handler's client and admin paths unreachable — the same
    # deadlock class as #2740/#1327. ANY is the honest floor: every role
    # reaches the handler, whose three-principal check is the real authz.
    # ADMIN_OR_CLIENT would still block the GPU owner from releasing their
    # own GPU. The entries stay ahead of the broader "/v1/market/gpu/*"
    # entry so they remain the explicit match for these two paths.
    "/v1/market/gpu/*/release": AuthLevel.ANY,
    "/v1/market/gpu/*/confirm": AuthLevel.ANY,
    # Details, DELETE and reviews all share /v1/market/gpu/{id}: the handlers
    # take AuthDep, so ANY is the honest floor for the whole path family
    # (#1073). The old "/v1/market/gpu/*/delete" entry matched no real route —
    # the real DELETE is /v1/market/gpu/{gpu_id}.
    "/v1/market/gpu/*": AuthLevel.ANY,
    # sync-offers is an admin batch op (handler requires AdminDep); MINER
    # here deadlocked the route — no role could pass both gates (#1327).
    "/v1/market/sync-offers": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/providers/*/capacity": AuthLevel.MINER,
    "/v1/tasks/ollama": AuthLevel.MINER,
    "/v1/state/dump": AuthLevel.ADMIN,
    "/v1/logout": AuthLevel.ANY,
    # These families all registered routes but had no matrix entry, so every
    # call resolved to DENY (#1073). Their handlers carry their own auth deps
    # (hipaa/economic-proposals require_auth, oracle set_price AdminDep), so
    # ANY is the matrix-level floor.
    "/v1/hipaa/*": AuthLevel.ANY,
    # #2377: compliance audit export is admin data — the handler's AdminDep
    # is the real gate; the matrix floor keeps the middleware consistent.
    "/v1/compliance/audit-logs": AuthLevel.ADMIN,
    "/v1/economic-proposals": AuthLevel.ANY,
    "/v1/economic-proposals/*": AuthLevel.ANY,
    "/v1/agent-creativity/*": AuthLevel.ANY,
    "/v1/oracle/*": AuthLevel.ANY,
    # Client routes. Admin wallets (operator accounts) also drive the customer
    # job/payment workflow, so these accept admin-or-client.
    "/v1/jobs": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/jobs/*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/gpu/purchase": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/gpu/quote": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/market/gpu/*/book": AuthLevel.ADMIN_OR_CLIENT,
    # D2: the bare collection path needs its own entry. get_auth_level() tries an
    # exact match and then fnmatch, and "/v1/payments" does not match
    # "/v1/payments/*" -- so POST /v1/payments fell through to the CORE-03
    # deny-by-default and answered 403 to every caller, client role included.
    # That endpoint is the only one that accepts a buyer-signed ESCROW_LOCK, so
    # with it unreachable no priced job could ever reach payment_status
    # "escrowed", and the G2 and G3 gates downstream of it were unreachable too.
    # "/v1/jobs" and "/v1/jobs/*" above are the same pair spelled correctly.
    "/v1/payments": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/payments/send": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/payments/*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/escrow/relay": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/escrow/release": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/escrow/refund": AuthLevel.ADMIN_OR_CLIENT,
    # #3019 AUTHZ-EXCHANGE-ADMIN-LOCKOUT-1: both authed handlers
    # (create-payment, payment-status/{id}) take AdminOrClientDep — admin
    # wallets drive the same customer exchange workflow as jobs/payments,
    # so CLIENT here 403'd every admin JWT in middleware before the handler
    # ran. rates/market-stats keep their exact NONE entries above; confirm-
    # payment has no auth dep but is a documented 501 stub for everyone.
    "/v1/exchange/*": AuthLevel.ADMIN_OR_CLIENT,
    # Admin or client routes
    "/v1/governance*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/grants*": AuthLevel.ADMIN_OR_CLIENT,
    # #3023 AUTHZ-DEVELOPERS-SELFREG-JWT-FRICTION-1: self-service developer
    # registration is public — the endpoint verifies the wallet signature +
    # fresh timestamp itself (same model as /v1/register + /v1/login), and
    # requiring a client JWT first was a chicken-and-egg dead end. Exact
    # entry beats the "/v1/developers*" wildcard; GET on this path resolves
    # to the {wallet_address} lookup and 404s harmlessly. POST
    # /v1/developers stays ADMIN_OR_CLIENT for the admin-provisioned flow.
    "/v1/developers/register": AuthLevel.NONE,
    "/v1/developers*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/staking*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/stake*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/rewards*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/developer-platform*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/portfolio*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/trading*": AuthLevel.ADMIN_OR_CLIENT,
    # Any authenticated token
    "/v1/cross-chain*": AuthLevel.ANY,
    "/v1/agent-identity*": AuthLevel.ANY,
    # IPFS-API-AUTHZ-1 (#1686): the mutating memory/pin surface is admin-or-
    # client — ANY let every role unpin arbitrary CIDs, pin unbounded content,
    # and enumerate agent memories on the shared Kubo node. Reads (retrieve,
    # list, stats, health) and the signature-gated island/swarm-key routes stay
    # under the "/v1/ipfs*" ANY floor below; exact entries win over the
    # wildcard in get_auth_level().
    "/v1/ipfs/upload": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/ipfs/batch-upload": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/ipfs/create-deal": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/ipfs/delete": AuthLevel.ADMIN_OR_CLIENT,
    # IPFS-AUTHZ-RESIDUAL-1 (#1766): reads that disclose per-agent memory CIDs
    # or pull arbitrary content through the shared Kubo node are gated to
    # admin/client like the mutating surface — ANY let every authenticated role
    # enumerate another agent's memories and retrieve any CID. Aggregate
    # stats/health and the signature/subscription-gated island swarm-key
    # routes stay under the "/v1/ipfs*" ANY floor.
    "/v1/ipfs/retrieve": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/ipfs/list/*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/ipfs*": AuthLevel.ANY,
    # #3021 AUTHZ-ANY-SURFACE-MUTATION-EXPOSURE-1 rulings.
    #
    # /v1/monitoring/dashboard* probes the node's internal service roster
    # (ports, localhost URLs, per-service health incl. response bodies) and
    # host psutil vitals — ops internals, not customer data → ADMIN. The
    # handlers carry no auth dep; the matrix is the only gate. The CLI
    # `monitor dashboard` command was moved to the admin credential to
    # match. /v1/monitoring/metrics stays ANY deliberately: it returns only
    # aggregate job/miner counts plus coarse host vitals, and it is consumed
    # cross-role by the public shop dashboard (website/dashboard.js, miner
    # and client credentials) and `aitbc monitor metrics|history` — no
    # narrower level admits that caller set without a fleet-visible break.
    "/v1/monitoring/dashboard*": AuthLevel.ADMIN,
    "/v1/monitoring*": AuthLevel.ANY,
    # /v1/analytics/economy/summary (#3136) — platform-wide aggregate
    # economics (GPU units, compute hours, job/escrow/payment volumes) for
    # dashboards, no per-user rows. Same caller shape as /v1/monitoring*
    # aggregates → ANY; exact entry, not a wildcard, so future analytics
    # routes are reviewed individually.
    "/v1/analytics/economy/summary": AuthLevel.ANY,
    # /v1/inference* — the direct Ollama passthrough. Handlers carry no auth
    # dep; the paid job path is /v1/jobs → miners and never touches this
    # router, so these endpoints are an opt-in convenience surface, not the
    # product path. POST generate/generate-stream/batch burn GPU →
    # ADMIN_OR_CLIENT (customer-role convention, admin wallets included).
    # POST models/{name}/pull downloads multi-GB weights to disk+network —
    # an ops mutation → ADMIN. GET models and GET health stay under the ANY
    # floor: model names/sizes and a liveness bit are not sensitive.
    "/v1/inference/generate*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/inference/batch": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/inference/models/*/pull": AuthLevel.ADMIN,
    "/v1/inference*": AuthLevel.ANY,
    # /v1/knowledge* — knowledge-graph create/contribute/join are writes to
    # a customer collaboration surface (handlers are stubs today, but the
    # routes are mutating by contract). No handler dep; customer-role
    # convention → ADMIN_OR_CLIENT for the whole family including reads
    # (graph contents are not public market data).
    "/v1/knowledge*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/agents*": AuthLevel.ANY,
    # PI-API-016: agent-performance handlers enforce per-agent ownership
    # (AgentIdentity owner wallet, admin, or the caller's own agent-session
    # JWT agent_id claim — #2418). The floor must be ANY, not
    # ADMIN_OR_CLIENT: agent-session JWTs carry role="agent" and were
    # denied here with a generic 403 before the ownership check could run
    # (#4024). ANY still keeps unauthenticated callers out; the handler's
    # agent_access_granted remains the real gate.
    "/v1/agent-performance*": AuthLevel.ANY,
    "/v1/multi-modal-rl*": AuthLevel.ANY,
    # /v1/edge-gpu* — node-local GPU inventory (nvidia-smi) plus miner-scoped
    # discover/metrics writes. No deployed caller; the real edge-gpu API is
    # /v1/market/edge-gpu/* on the gpu/edge services. MINER: the surface is
    # provider-side, and /discover's caller-asserted miner_id is now bound to
    # the authenticated miner in the handler (#3021).
    "/v1/edge-gpu*": AuthLevel.MINER,
    "/v1/bounty*": AuthLevel.ANY,
    "/v1/reputation*": AuthLevel.NONE,
    "/v1/services*": AuthLevel.ANY,
    "/v1/disputes*": AuthLevel.ANY,
    # /v1/zk* stays ANY deliberately (#3021): the legitimate caller set spans
    # every role — miners via the MCP zk tools (auth='miner'), operators via
    # `aitbc zk` (admin or client JWT), and job-receipt verification is part
    # of the public trust surface. No narrower AuthLevel admits miner+admin+
    # client without re-breaking one of them (the #2740/#3018 deadlock
    # class). Handlers carry no auth dep; the compute is bounded by
    # @rate_limit and the snarkjs subprocess pool (CE-002).
    "/v1/zk*": AuthLevel.ANY,
    # /v1/fhe* — homomorphic encrypt/decrypt/add/multiply/inference are
    # expensive compute on caller-supplied ciphertexts; handlers take
    # AuthDep but the matrix is the role gate. No deployed caller; the
    # surface is optional (tenseal) → customer roles, admin wallets
    # included (#3021).
    "/v1/fhe*": AuthLevel.ADMIN_OR_CLIENT,
    # /v1/ml-zk* — snarkjs proving is the most expensive compute in this
    # family (bounded subprocess pool + rate limit). Published via the
    # api-v2 gateway for customer/agent ML-proof flows → ADMIN_OR_CLIENT
    # (#3021). Verify/circuits ride the same floor: path-level matrix
    # cannot split them without a handler dep, and the whole family is a
    # customer product surface.
    "/v1/ml-zk*": AuthLevel.ADMIN_OR_CLIENT,
    "/v1/islands*": AuthLevel.ANY,
    "/v1/web-vitals*": AuthLevel.ANY,
    "/v1/users/me": AuthLevel.ANY,
    "/v1/users/*/transactions": AuthLevel.ANY,
    "/v1/users/*/balance": AuthLevel.ANY,
}


# Write floors for public-read entries. An AuthLevel.NONE wildcard is meant to
# open *reads* — but the lookup is path-only, so it used to open every write
# route under the wildcard too. That is how ``/v1/reputation*`` let anyone on
# the internet rewrite miner reputation, which dispatch reads. A write method
# (non-GET/HEAD/OPTIONS) that resolves to NONE is raised to the floor listed
# here; intentional public writes like /v1/register and /v1/login keep their
# own exact entries and are not affected.
ROUTE_WRITE_FLOORS: dict[str, AuthLevel] = {
    "/v1/reputation*": AuthLevel.ANY,
}

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _lookup_level(path: str, matrix: dict[str, AuthLevel]) -> AuthLevel | None:
    """Exact match, then the most specific wildcard pattern.

    ``fnmatch`` ``*`` crosses ``/``, so a broad entry like ``/v1/market/gpu/*``
    also matches ``/v1/market/gpu/{id}/book`` — under first-match dict order it
    shadowed the ``/v1/market/gpu/*/book`` ADMIN_OR_CLIENT entry declared later
    (#3017). Longest-pattern-wins makes declaration order irrelevant except
    for equal-length ties, which keep dict order.
    """
    if path in matrix:
        return matrix[path]
    best: tuple[str, AuthLevel] | None = None
    for pattern, level in matrix.items():
        if "*" not in pattern or not fnmatch.fnmatch(path, pattern):
            continue
        if best is None or len(pattern) > len(best[0]):
            best = (pattern, level)
    return best[1] if best is not None else None


def get_auth_level(path: str, method: str = "GET", matrix: dict[str, AuthLevel] | None = None) -> AuthLevel:
    """Get required auth level for a given path (and method).

    Args:
        path: Request path.
        method: HTTP method. Reads get the matrix level as before; a write
            that resolves to NONE is raised to that pattern's write floor.
        matrix: Optional custom security matrix. Defaults to ROUTE_SECURITY_MATRIX.

    Returns:
        Required auth level.
    """
    route_matrix = matrix or ROUTE_SECURITY_MATRIX
    level = _lookup_level(path, route_matrix)

    # Unregistered routes default to deny (CORE-03)
    if level is None:
        return AuthLevel.DENY

    if method.upper() not in _READ_METHODS and level == AuthLevel.NONE:
        floor = _lookup_level(path, ROUTE_WRITE_FLOORS)
        if floor is not None:
            return floor
    return level


def check_role_match(required_level: AuthLevel, user_role: str | None) -> bool:
    """Check if user role matches required auth level.

    Args:
        required_level: Required auth level.
        user_role: User's role from token.

    Returns:
        True if role matches, False otherwise.
    """
    if required_level == AuthLevel.NONE:
        return True
    if required_level == AuthLevel.ANY:
        return user_role is not None
    if required_level == AuthLevel.ADMIN:
        return user_role == "admin"
    if required_level == AuthLevel.CLIENT:
        return user_role == "client"
    if required_level == AuthLevel.MINER:
        return user_role == "miner"
    if required_level == AuthLevel.ADMIN_OR_CLIENT:
        return user_role in ("admin", "client")
    if required_level == AuthLevel.DENY:
        return False
    return False  # type: ignore[unreachable]


__all__ = ["AuthLevel", "ROUTE_SECURITY_MATRIX", "check_role_match", "get_auth_level"]
