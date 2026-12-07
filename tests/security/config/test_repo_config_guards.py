"""Repo-static config assertions — the ``config/`` tier of the security suite.

Complements ``test_nginx_route_scope.py`` (nginx reference config) with the
remaining config-layer pins approved under the #1196 suite layout:

* env-file / systemd-unit expectations that are checkable without a host
* ``JWT_NO_EXPIRATION`` consumer guard — no repo-carried config may enable
  non-expiring tokens
* ``GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE`` must stay off in repo config — the
  #1159 Phase-B gate is explicit; a config file silently flipping it would
  change validator auth semantics without a code review
* env examples must not carry live-looking secrets

Host-managed values (real env files under ``/etc/aitbc``, live nginx vhosts,
live unit drop-ins) are out of scope — those belong to the live-probe tier.
Everything here asserts on files tracked in this repository only.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

_EXCLUDE_DIRS = {".git", "node_modules", "venv", ".venv", "data", "__pycache__", ".mypy_cache", ".ruff_cache"}


def _repo_files(suffixes: tuple[str, ...]) -> list[Path]:
    """Tracked-looking files under the repo matching suffixes, minus noise dirs."""
    out: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        if any(part in _EXCLUDE_DIRS for part in path.relative_to(REPO_ROOT).parts):
            continue
        out.append(path)
    return out


# env examples have compound names (.env.example, .env.open-island, ...).
_ENV_FILES = [
    p
    for p in REPO_ROOT.rglob("*")
    if p.is_file()
    and (p.name.startswith(".env") or p.name.endswith(".env.example") or ".env." in p.name)
    and not any(part in _EXCLUDE_DIRS for part in p.relative_to(REPO_ROOT).parts)
]
_SERVICE_FILES = list(_repo_files((".service",)))

_TRUTHY = r"(?i)^\s*[\"']?(1|true|yes|on)[\"']?\s*$"


def _env_assignments(path: Path) -> list[tuple[str, str]]:
    """Yield (name, value) pairs from env-style files and systemd units."""
    pairs: list[tuple[str, str]] = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # systemd: Environment="NAME=value" / Environment=NAME=value
        m = re.match(r'(?:Environment=)?"?([A-Za-z_][A-Za-z0-9_]*)=(.*)"?\s*$', line)
        if m:
            pairs.append((m.group(1), m.group(2).strip().strip('"')))
    return pairs


# ── JWT_NO_EXPIRATION consumer guard ──────────────────────────────────


def test_no_repo_config_enables_jwt_no_expiration() -> None:
    """``JWT_NO_EXPIRATION`` makes access *and* refresh tokens non-expiring
    (aitbc/auth/jwt.py). No env example or unit file in the repo may carry a
    truthy value — enabling it is an operator decision that lives in host env
    files, never in tracked config."""
    offenders: list[str] = []
    for path in _ENV_FILES + _SERVICE_FILES:
        for name, value in _env_assignments(path):
            if name == "JWT_NO_EXPIRATION" and re.match(_TRUTHY, value):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: JWT_NO_EXPIRATION={value}")
    assert not offenders, "repo config enables non-expiring JWTs:\n" + "\n".join(offenders)


# ── #1159 Phase-B flag must stay off in repo config ────────────────────


def test_no_repo_config_enables_chain_scope_flag() -> None:
    """``GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE`` flips gossip auth to chain-bound
    scopes — a consensus-adjacent semantic change gated as Phase-B. Repo
    config must not enable it; the flip is an explicit ops action."""
    offenders: list[str] = []
    for path in _ENV_FILES + _SERVICE_FILES:
        for name, value in _env_assignments(path):
            if name == "GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE" and re.match(_TRUTHY, value):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: GOSSIP_AUTH_REQUIRE_CHAIN_SCOPE={value}")
    assert not offenders, "repo config enables the Phase-B gossip flag:\n" + "\n".join(offenders)


# ── systemd unit: api-gateway trusted-proxy args (#1189 / R9-4) ────────


@pytest.fixture(scope="module")
def gateway_unit() -> str:
    unit = REPO_ROOT / "apps" / "api-gateway" / "aitbc-api-gateway.service"
    assert unit.exists(), f"missing unit: {unit}"
    return unit.read_text()


def test_gateway_unit_trusts_only_loopback_proxy(gateway_unit: str) -> None:
    """The unit must keep ``--proxy-headers --forwarded-allow-ips 127.0.0.1``:
    without them uvicorn ignores XFF, the rate limiter collapses to a single
    127.0.0.1 bucket (R9-4), and client identity is lost. Widening
    ``--forwarded-allow-ips`` beyond loopback re-opens the spoofable-identity
    class (#1177/#1189)."""
    assert "--proxy-headers" in gateway_unit, "--proxy-headers missing from gateway unit"
    assert re.search(r"--forwarded-allow-ips\s+127\.0\.0\.1(?![\d.])", gateway_unit), (
        "--forwarded-allow-ips is not pinned to 127.0.0.1 — forwarded identity would be trusted from non-loopback peers"
    )


def test_gateway_unit_keeps_sandbox_directives(gateway_unit: str) -> None:
    for directive in ("NoNewPrivileges=yes", "ProtectSystem=", "PrivateTmp=yes"):
        assert directive in gateway_unit, f"{directive} missing from gateway unit"


def test_gateway_unit_pins_loopback_bind_host(gateway_unit: str) -> None:
    """``API_GATEWAY_BIND_HOST`` must stay ``127.0.0.1``: nginx proxies
    localhost:8201 on every host, so a unit edit silently restoring
    ``0.0.0.0`` re-opens the direct-exposure class #1731 documented. A
    deployment whose TLS terminator lives on another host overrides via
    host env, never via this file."""
    assert re.search(r"Environment=\"?API_GATEWAY_BIND_HOST=127\.0\.0\.1\"?", gateway_unit), (
        "API_GATEWAY_BIND_HOST is not pinned to 127.0.0.1 in aitbc-api-gateway.service"
    )


def test_gateway_unit_loads_host_env_file(gateway_unit: str) -> None:
    """``API_GATEWAY_KEY`` must be declared via ``EnvironmentFile``, not only
    via an undocumented host drop-in (#1990). Without this line a fresh
    deploy would start the gateway with an empty key and fail closed on every
    authenticated route."""
    assert re.search(r"^EnvironmentFile=-?/etc/aitbc/%N\.env", gateway_unit, re.MULTILINE), (
        "aitbc-api-gateway.service does not declare EnvironmentFile=/etc/aitbc/%N.env"
    )


# ── systemd units: bind-host envs stay loopback (#1762) ────────────────

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_BIND_HOST_NAME = re.compile(r"^(?:[A-Z0-9]+_)*BIND_HOST$|^(?:APP|EXCHANGE)_HOST$")
# Deliberate exceptions: none. Every tracked unit binds loopback by
# default (#1871 closed the last one — aitbc-blockchain-rpc shipped
# RPC_BIND_HOST=0.0.0.0 while the live fleet pinned 127.0.0.1 via env
# files, so a fresh deploy silently exposed the full RPC surface). Widening
# a bind is an ops decision made in host env files, not unit edits.
_BIND_HOST_ALLOWLIST: set[tuple[str, str]] = set()


def test_service_units_bind_loopback_by_default() -> None:
    """Every ``*_BIND_HOST``/``BIND_HOST`` env (plus the ``APP_HOST`` /
    ``EXCHANGE_HOST`` bind-policy vars) in a tracked unit must resolve to
    loopback, and no unit may hardcode ``--host 0.0.0.0`` in ExecStart.
    A silent ``0.0.0.0`` restores the exposure #1731 closed; widening a
    bind is an ops decision made in host env files, not unit edits."""
    offenders: list[str] = []
    for path in _SERVICE_FILES:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(errors="replace")
        if "--host 0.0.0.0" in text:
            offenders.append(f"{rel}: ExecStart hardcodes --host 0.0.0.0")
        for name, value in _env_assignments(path):
            if not _BIND_HOST_NAME.match(name):
                continue
            if (rel, name) in _BIND_HOST_ALLOWLIST:
                continue
            if value not in _LOOPBACK:
                offenders.append(f"{rel}: {name}={value} is not loopback")
    assert not offenders, "service units bind non-loopback addresses:\n" + "\n".join(offenders)


# ── env examples must not carry live-looking secrets ───────────────────

_SECRET_VALUE = re.compile(
    r"(?i)(private[_-]?key|secret|passwd|password|api[_-]?key|token|seed[_-]?phrase)"
    r"[\"']?\s*[:=]\s*[\"']?"
    r"(?!\s*$|\s*#|<|\.\.\.|example|placeholder|your[-_]|change[-_]|xxx|REDACTED)"
    r"[^\s\"'#]{16,}"
)
_PRIVKEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def test_env_examples_carry_no_secret_material() -> None:
    """Env examples/templates must use placeholders, not values that look
    like real credentials (long high-entropy strings on secret-named vars,
    or PEM private-key blocks)."""
    offenders: list[str] = []
    for path in _ENV_FILES:
        text = path.read_text(errors="replace")
        rel = path.relative_to(REPO_ROOT)
        for i, line in enumerate(text.splitlines(), 1):
            if _PRIVKEY_BLOCK.search(line):
                offenders.append(f"{rel}:{i}: PEM private key block")
            elif _SECRET_VALUE.search(line):
                offenders.append(f"{rel}:{i}: secret-named var with non-placeholder value")
    assert not offenders, "env examples carry secret-looking material:\n" + "\n".join(offenders)


# ── #4439: unit secret scoping — p2p and event-bridge ────────────────


def _unit_text(rel: str) -> str:
    path = REPO_ROOT / rel
    assert path.exists(), f"missing unit: {rel}"
    return path.read_text()


def test_p2p_unit_does_not_load_validator_secrets() -> None:
    """``aitbc-blockchain-p2p`` is the gossip relay — it never signs
    consensus messages, so ``validator-secrets.env`` (PROPOSER_KEY /
    VALIDATOR_KEYS) must stay out of its environment. Hub already runs it
    this way via a host-only drop-in; the repo unit must match so a fresh
    install (hub1 failover, sandbox, setup.sh) does not hand signing keys
    to the relay."""
    text = _unit_text("apps/blockchain-node/aitbc-blockchain-p2p.service")
    env_files = re.findall(r"^EnvironmentFile=.*$", text, re.MULTILINE)
    assert not any("validator-secrets.env" in line for line in env_files), (
        "p2p unit loads validator-secrets.env — the gossip relay must not see consensus-signing keys"
    )
    # hub parity: the drop-in keeps the cluster secrets bundle for p2p
    assert any("blockchain-secrets.env" in line for line in env_files)


def test_event_bridge_unit_loads_only_per_unit_env_for_gossip() -> None:
    """``aitbc-blockchain-event-bridge`` is a localhost gossip subscriber —
    it needs ``GOSSIP_BROADCAST_URL`` and nothing from the cluster secrets
    bundle. The repo unit must source the per-unit ``%N.env`` file, not
    ``blockchain-secrets.env`` (which carries VALIDATOR-adjacent RPC keys,
    JWT_SECRET, etc.)."""
    text = _unit_text("apps/blockchain-event-bridge/aitbc-blockchain-event-bridge.service")
    env_files = re.findall(r"^EnvironmentFile=.*$", text, re.MULTILINE)
    assert not any("blockchain-secrets.env" in line for line in env_files), (
        "event-bridge unit loads blockchain-secrets.env — a fresh install would hand cluster secrets to a localhost subscriber"
    )
    assert any(re.search(r"%N\.env", line) for line in env_files), (
        "event-bridge unit lacks the per-unit %N.env EnvironmentFile"
    )


def test_setup_credentials_backfills_event_bridge_gossip_url() -> None:
    """``setup_credentials`` must consolidate ``GOSSIP_BROADCAST_URL`` into
    ``aitbc-blockchain-event-bridge.env`` — with the secrets bundle off the
    unit, a fresh install still needs the broadcast URL delivered."""
    setup = (REPO_ROOT / "scripts/deployment/setup.sh").read_text()
    m = re.search(r"^setup_credentials\(\) \{(.*?)^\}", setup, re.S | re.M)
    assert m, "setup_credentials not found"
    body = m.group(1)
    assert "aitbc-blockchain-event-bridge.env" in body, "setup_credentials does not provision the event-bridge %N.env file"
    assert re.search(r"GOSSIP_BROADCAST_URL", body)


# ── #4440: island units must pin ChainSettings off the main env file ──


def test_island_units_pin_chain_env_file() -> None:
    """``ChainSettings`` defaults its pydantic ``env_file`` to
    ``/etc/aitbc/blockchain.env`` — the MAIN chain's file — so every repo
    unit that runs ``aitbc_chain`` for an island chain must set
    ``AITBC_CHAIN_ENV_FILE`` to the island env file. Without the pin,
    main-chain flips (gossip auth, consensus heights, PBFT gates) leak
    into the island at its next restart — the #4440/#4441 stall."""
    island_units = [p for p in _SERVICE_FILES if "-island" in p.name and "aitbc_chain" in p.read_text(errors="replace")]
    assert island_units, "expected repo island units running aitbc_chain"
    for unit in island_units:
        text = unit.read_text(errors="replace")
        rel = unit.relative_to(REPO_ROOT).as_posix()
        assert re.search(
            r"^Environment=AITBC_CHAIN_ENV_FILE=/etc/aitbc/blockchain-island\.env\s*$",
            text,
            re.MULTILINE,
        ), f"{rel}: island unit does not pin AITBC_CHAIN_ENV_FILE"
