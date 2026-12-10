"""Regression pins for the nginx allowlist class (#1203).

Static assertions on the repo-carried reference config
(``examples/nginx/nginx-aitbc.conf.example``). These pin the security
properties fixed under #1200 (``/exchange/`` wallet-route scope),
#1202 (``/v1/bridge/`` scoping) and the realip trust structure that
#1193 hardened host-side — a revert of any of them fails here instead of
silently re-exposing the surface.

Host-managed configs (live hub vhost, edge realip) are covered by
the live-probe tier, not this file — see the #1196 suite-layout proposal.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
NGINX_EXAMPLE = REPO_ROOT / "examples" / "nginx" / "nginx-aitbc.conf.example"
NGINX_CONFD = REPO_ROOT / "examples" / "nginx" / "conf.d"


@pytest.fixture(scope="module")
def nginx_conf() -> str:
    """The shipped nginx surface: the vhost example plus the conf.d
    http-context snippets it references.

    ``limit_req_zone``/``proxy_cache_path`` are http-context directives —
    they cannot live inside the vhost file, so efbc32731d moved them into
    ``examples/nginx/conf.d/*.conf`` (#4144). Concatenating them after the
    example keeps every location-level pin unchanged (the snippets carry
    no ``location`` blocks) while the zone declarations resolve again
    (#4298).
    """
    assert NGINX_EXAMPLE.exists(), f"missing reference config: {NGINX_EXAMPLE}"
    parts = [NGINX_EXAMPLE.read_text()]
    for snippet in sorted(NGINX_CONFD.glob("*.conf")):
        parts.append(f"\n# ── {snippet.name} ──\n" + snippet.read_text())
    return "\n".join(parts)


def _location_blocks(conf: str) -> list[str]:
    """Return each ``location ... { ... }`` block body (non-greedy)."""
    return re.findall(r"location\s+[^\n{]+\{(.*?)\n    \}", conf, re.DOTALL)


# ── #1200: /exchange/ must not blanket-proxy the whole wallet app ──────


def test_no_blanket_exchange_prefix_location(nginx_conf: str) -> None:
    """``location /exchange/ { proxy_pass http://wallet_service/; }`` exposed
    /v1/wallets admin CRUD, /v1/rpc JSON-RPC and receipts publicly
    (R10-WALLET-EXPOSE-1). Only scoped regex locations may remain."""
    assert not re.search(r"location\s+/exchange/\s*\{", nginx_conf), (
        "blanket prefix location /exchange/ reintroduced — wallet admin surface would be public again (#1200)"
    )
    # The dangerous strip-prefix proxy_pass must not appear anywhere.
    assert "proxy_pass http://wallet_service/;" not in nginx_conf


def test_exchange_scoped_public_regex_present(nginx_conf: str) -> None:
    assert re.search(r"location\s+~\s+\^/exchange/v1/\(exchange\|bridge\|receipts\)", nginx_conf), (
        "public /exchange/ scope regex missing — legit exchange-facing wallet routes would 404"
    )


def _block_after(conf: str, location_re: str, span: int = 1200) -> str:
    """Return the text following a location header match (bounded span)."""
    m = re.search(location_re, conf)
    assert m, f"location matching {location_re!r} not found"
    return conf[m.start() : m.start() + span]


def test_exchange_admin_verify_complete_loopback_only(nginx_conf: str) -> None:
    body = _block_after(nginx_conf, r"location ~ \^/exchange/v1/exchange/deposits/\[\^/\]\+/\(verify\|complete\)/\?\$ \{")
    assert "deny all;" in body and "allow 127.0.0.1;" in body


# ── #1202: /v1/bridge/ must not blanket-proxy without scoping ──────────


def test_no_blanket_bridge_prefix_location(nginx_conf: str) -> None:
    """``location /v1/bridge/`` as a plain prefix proxied every bridge route
    publicly with no per-route review (R10-BRIDGE-EXPOSE-1)."""
    assert not re.search(r"location\s+/v1/bridge/\s*\{", nginx_conf), (
        "blanket prefix location /v1/bridge/ reintroduced (#1202)"
    )


def test_bridge_ops_admin_routes_loopback_only(nginx_conf: str) -> None:
    match = re.search(
        r"location\s+~\s+\^/v1/bridge/\(poll\|polling\)\(/\|\$\)\s*\{(.*?)\n    \}",
        nginx_conf,
        re.DOTALL,
    )
    assert match, "ops-only /v1/bridge/(poll|polling) loopback block missing (#1202)"
    body = match.group(1)
    assert "deny all;" in body and "allow 127.0.0.1;" in body


def test_bridge_public_regex_present(nginx_conf: str) -> None:
    assert re.search(r"location\s+~\s+\^/v1/bridge/\s*\{", nginx_conf), "public /v1/bridge/ catch-all regex missing (#1202)"


def test_bridge_enumerable_lists_still_loopback(nginx_conf: str) -> None:
    """The /deposits|/withdrawals index regex predates #1202 — pin it so a
    refactor cannot silently re-enumerate bridge records."""
    body = _block_after(nginx_conf, r"location ~ \^/v1/bridge/\(deposits\|withdrawals\)/\?\$ \{")
    assert "deny all;" in body


# ── wallet admin prefix stays loopback-only (pre-existing, pin it) ─────


def test_v1_wallets_prefix_loopback_only(nginx_conf: str) -> None:
    match = re.search(r"location\s+/v1/wallets\s*\{(.*?)\n    \}", nginx_conf, re.DOTALL)
    assert match, "/v1/wallets location missing"
    body = match.group(1)
    assert "deny all;" in body and "allow 127.0.0.1;" in body


# ── escrow mutation allowlist (same defect class, pin it) ─────────────


def test_escrow_mutations_ip_allowlisted(nginx_conf: str) -> None:
    match = re.search(r"location\s+/rpc/escrow/\s*\{(.*?)\n    \}", nginx_conf, re.DOTALL)
    assert match, "/rpc/escrow/ location missing"
    body = match.group(1)
    assert "limit_except GET" in body and "deny all;" in body


# ── #1193-adjacent: realip trust structure in the reference config ─────


def test_realip_block_present_and_recursive(nginx_conf: str) -> None:
    """The reference config must carry the realip directives #1193 hardened
    host-side: a trusted-proxy set, X-Real-IP header, recursive resolution.
    (The trusted-IP *values* are deployment-specific and live-probe covered.)"""
    assert re.search(r"set_real_ip_from\s+\S+;", nginx_conf), "set_real_ip_from missing"
    assert re.search(r"real_ip_header\s+X-Real-IP;", nginx_conf), "real_ip_header missing"
    assert re.search(r"real_ip_recursive\s+on;", nginx_conf), "real_ip_recursive on missing"


def test_forwarded_headers_use_realip_peer(nginx_conf: str) -> None:
    """Upstream header injection must use the post-realip peer
    (``$remote_addr``), never the client-supplied forwarded values."""
    bodies = _location_blocks(nginx_conf)
    assert bodies, "no location blocks parsed"
    for body in bodies:
        if "proxy_set_header X-Real-IP" in body:
            assert "proxy_set_header X-Real-IP $remote_addr;" in body, "a location injects X-Real-IP from a non-realip source"


# ── #1694: X-Forwarded-Proto must be the connection scheme, not the
# client-supplied header (the sibling proxy examples already use $scheme) ──


def test_forwarded_proto_uses_connection_scheme(nginx_conf: str) -> None:
    """``$http_x_forwarded_proto`` echoes the raw client header — a client can
    claim ``https`` on a plain-http request and the backend sees a spoofed
    scheme. Every location must pass ``$scheme`` instead."""
    assert "$http_x_forwarded_proto" not in nginx_conf, "client-controlled X-Forwarded-Proto passthrough present — use $scheme"
    proto_lines = [ln for ln in nginx_conf.splitlines() if "proxy_set_header X-Forwarded-Proto" in ln]
    assert proto_lines, "no X-Forwarded-Proto headers found"
    for ln in proto_lines:
        assert ln.rstrip().endswith("$scheme;"), f"X-Forwarded-Proto not sourced from $scheme: {ln.strip()}"


# ── #1204: public-by-policy gated bridge reads get edge key injection ──
#
# With WALLET_AUTH_ENABLED=true the wallet app 401s admin routes without
# X-API-Key. Five bridge routes are public-by-policy (remote shop nodes +
# exchange UI): settlements, float, sell/config-status, sell/quote, sell/list
# (#1458 added sell/list to the admin-keyed set and to the edge injection).
# The edge
# injects the per-host key for exactly those paths on both the /v1/bridge/
# and /exchange/v1/bridge/ aliases; every other gated route gets no
# injection and stays 401 publicly.

_KEY_MARKER = "__WALLET_API_KEY__"
# Literal conf text of the allowlisted path group (escaped for regex use).
_GATED_PUBLIC_RE = r"settlements\|float\|sell/\(config-status\|quote\|list\)"
_GATED_PUBLIC_LITERAL = "settlements|float|sell/(config-status|quote|list)"


def _location_body_at(conf: str, location_re: str) -> str:
    match = re.search(location_re + r"\s*\{(.*?)\n    \}", conf, re.DOTALL)
    assert match, f"location matching {location_re!r} not found"
    return match.group(1)


def test_bridge_gated_public_reads_key_injected(nginx_conf: str) -> None:
    body = _location_body_at(nginx_conf, rf"location ~ \^/v1/bridge/\({_GATED_PUBLIC_RE}\)/\?\$")
    assert f"proxy_set_header X-API-Key {_KEY_MARKER};" in body
    assert "proxy_pass http://wallet_service;" in body


def test_exchange_alias_gated_public_reads_key_injected(nginx_conf: str) -> None:
    body = _location_body_at(nginx_conf, rf"location ~ \^/exchange/v1/bridge/\({_GATED_PUBLIC_RE}\)/\?\$")
    assert f"proxy_set_header X-API-Key {_KEY_MARKER};" in body
    assert "rewrite ^/exchange/(.*)$ /$1 break;" in body
    assert "proxy_pass http://wallet_service;" in body


def test_key_injection_only_on_allowlisted_locations(nginx_conf: str) -> None:
    """The key directive may appear in exactly the two allowlisted locations —
    a third injection point would silently widen the keyed surface."""
    directive = f"proxy_set_header X-API-Key {_KEY_MARKER};"
    assert nginx_conf.count(directive) == 2, (
        f"expected the key directive in exactly 2 locations, found {nginx_conf.count(directive)}"
    )


def test_bridge_catchall_has_no_key_injection(nginx_conf: str) -> None:
    """The /v1/bridge/ catch-all must NOT inject the key — gated routes not
    on the public allowlist (poll*, future additions) stay 401 publicly."""
    body = _location_body_at(nginx_conf, r"location ~ \^/v1/bridge/")
    assert "X-API-Key" not in body


def test_exchange_generic_block_has_no_key_injection(nginx_conf: str) -> None:
    """The generic /exchange/v1/(exchange|bridge|receipts) block must NOT
    inject — only the allowlisted bridge paths carry the key."""
    body = _location_body_at(nginx_conf, r"location ~ \^/exchange/v1/\(exchange\|bridge\|receipts\)\(/\|\$\)")
    assert "X-API-Key" not in body


def test_key_injected_locations_precede_catchalls(nginx_conf: str) -> None:
    """nginx regex locations match first-hit: the injected locations must
    sit BEFORE the catch-alls they carve out of, on both prefixes."""
    injected = nginx_conf.index(f"^/v1/bridge/({_GATED_PUBLIC_LITERAL})")
    catchall = nginx_conf.index(r"location ~ ^/v1/bridge/ {")
    assert injected < catchall, "key-injected /v1/bridge/ location must precede the catch-all"

    injected_ex = nginx_conf.index("^/exchange/v1/bridge/(settlements")
    generic_ex = nginx_conf.index(r"location ~ ^/exchange/v1/(exchange|bridge|receipts)")
    assert injected_ex < generic_ex, "key-injected /exchange/ bridge location must precede the generic exchange block"


# ── #4537: public coordinator market surface is exactly gpu/list ───────


def test_market_coordinator_family_regex_not_reintroduced(nginx_conf: str) -> None:
    """#1184 removed the broad coordinator market regex from the public
    perimeter; #2155 needed only ``/v1/market/gpu/list``. Restoring the
    whole family again re-exposes per-booking ``/v1/market/orders`` rows
    and the other coordinator duplicate surfaces (#4537)."""
    assert not re.search(
        r"location\s+~\s+\^/v1/market/\(gpu\|providers\|bonds\|miner-offers\|native-energy\|orders\|pricing\|sync-offers\)",
        nginx_conf,
    ), "broad coordinator market family regex reintroduced (#4537)"


def test_market_gpu_list_is_the_only_coordinator_exact(nginx_conf: str) -> None:
    body = _location_body_at(nginx_conf, r"location = /v1/market/gpu/list")
    assert "proxy_pass http://coordinator_api;" in body
    for path in ("offers", "plugins", "orders"):
        assert not re.search(rf"location\s+=\s+/v1/market/{path}\s*\{{", nginx_conf), (
            f"coordinator exact /v1/market/{path} location present — the public marketplace split is widened again (#4537)"
        )


# ── #1875 F5/F6: public mutating surfaces get edge rate limits; the
# agent-coordinator /v1/metrics* family leaves the public regex ─────────


def test_agent_coordinator_v1_family_excludes_metrics(nginx_conf: str) -> None:
    """``/v1/metrics*`` must not be proxied publicly: the monitoring router
    requires an authenticated principal and Prometheus scrapes loopback
    directly. Leaving ``metrics`` in the family regex would advertise a
    public route that only 401s — and any future auth regression would
    expose it silently. The path must fall through to ``location /v1/``
    (return 404)."""
    match = re.search(
        r"location\s+~\s+\^/v1/\(([^)]+)\)\(/\|\$\)\s*\{",
        nginx_conf,
    )
    assert match, "agent-coordinator /v1/ family regex missing"
    families = match.group(1)
    assert "metrics" not in families.split("|"), "metrics still in the public agent-coordinator /v1/ family regex (#1875 F6)"


def test_public_rate_limit_zones_declared(nginx_conf: str) -> None:
    """The http-context zone declarations ship as commented conf.d text —
    pin them so the location-level ``limit_req zone=aitbc_*`` directives
    below never reference an undeclared zone."""
    for zone in ("aitbc_api", "aitbc_rpc", "aitbc_agent", "aitbc_edge"):
        assert re.search(rf"limit_req_zone \$binary_remote_addr zone={zone}:", nginx_conf), (
            f"{zone} limit_req_zone declaration missing from the http-context block (#1875 F5)"
        )


@pytest.mark.parametrize(
    "location_re",
    [
        r"location /api/",
        r"location /rpc/",
        r"location /rpc/escrow/",
        r"location /c/",
        r"location /v1/jobs",
        r"location /v1/payments",
        r"location /v1/miners/",
        r"location /v1/monitoring/",
        r"location /v1/reputation/",
        r"location /v1/exchange/",
        r"location /v1/exchange/history",
        r"location = /v1/market/gpu/list",
        r"location /v1/market/",
        r"location ~ \^/v1/bridge/\(settlements\|float\|sell/\(config-status\|quote\|list\)\)/\?\$",
        r"location ~ \^/v1/bridge/ ",
        r"location ~ \^/exchange/v1/\(exchange\|bridge\|receipts\)\(/\|\$\)",
        r"location /agent/api/v1/",
        r"location /agent/api/v1/agent/",
        r"location /agent/v1/",
        r"location ~ \^/agent/\(messages\|auth\|keys\|workflows\|coin-requests\|ws\)\(/\.\*\)\?\$",
        r"location /api/v1/agent/",
        r"location /api/v1/agent/coin-requests/",
        r"location /api/v1/agent/messages/",
        r"location /pool-hub/",
        r"location /ollama/",
    ],
)
def test_public_mutating_locations_rate_limited(nginx_conf: str, location_re: str) -> None:
    """Every public mutating/high-traffic proxy location added under #1875
    must carry a ``limit_req`` against one of the declared zones — the
    in-app limiters are per-worker, so the edge is the only fleet-wide
    budget."""
    body = _location_body_at(nginx_conf, location_re)
    assert re.search(r"limit_req zone=aitbc_(api|rpc|agent|edge) ", body), (
        f"{location_re} has no aitbc_* limit_req — uncovered public surface (#1875 F5)"
    )


def test_metrics_family_fallthrough_returns_404(nginx_conf: str) -> None:
    """The ``location /v1/`` prefix catch-all must still exist and 404 —
    it is what /v1/metrics* now resolves to publicly."""
    match = re.search(r"location /v1/ \{(.*?)\n    \}", nginx_conf, re.DOTALL)
    assert match, "location /v1/ catch-all missing"
    assert "return 404;" in match.group(1)
