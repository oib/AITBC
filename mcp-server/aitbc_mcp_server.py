#!/usr/bin/env python3
"""AITBC Model Context Protocol (MCP) server.

Exposes tools for operating AITBC nodes over SSH on the live AITBC hosts.
Role-to-host mapping is loaded from an external config file or environment
variable; it is not hardcoded in this file.  Capabilities are intentionally
safe by default:

* Read-only inspection tools use ``ToolAnnotations(read_only_hint=True)``.
* Destructive tools default to ``dry_run=True`` and additionally require
  ``confirm=True`` before they actually execute a command on a remote host.

Environment variables
---------------------
AITBC_MCP_HOSTS         JSON string with role/host mapping.
AITBC_MCP_HOSTS_FILE    Path to a JSON/YAML hosts config file.
AITBC_MCP_SSH_USER      Documentary default SSH user for list_nodes; does not
                        override ssh-config aliases unless also set as ssh_user
                        in the hosts map file/JSON (Refs #2292).
AITBC_MCP_DEFAULT_HOST  Fallback host when no role is given.
AITBC_MCP_LOG_LEVEL     Server log level (default: INFO).
AITBC_MCP_SECRETS_DIR   Directory the secret-file tools
                        (get_ipfs_rental_token, register_ipfs_rental_token)
                        may read secret files from; unset refuses all reads
                        (#4155).

The server speaks stdio MCP transport, which is what Devin CLI expects for a
local command-based MCP server.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
# re-exported for aitbc_mcp_*_tools and tests

from aitbc_mcp_cli_tools_generated_groups import (  # noqa: F401
    GENERATED_AITBC_GROUPS,
    GENERATED_DESTRUCTIVE_AITBC_PATHS,
    GENERATED_READ_ONLY_AITBC_PATHS,
)
from aitbc_mcp_mask import mask_envelope

mcp = MCPServer("aitbc", log_level=os.getenv("AITBC_MCP_LOG_LEVEL", "INFO"))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

NodeRole = Literal["hub", "customer", "shop", "follower", "customer2", "follower2"]

LOCAL_MODE = os.getenv("AITBC_MCP_LOCAL", "").lower() in {"1", "true", "yes", "on"}

# Cache for the external role/host configuration.
_HOSTS_CONFIG: dict[str, Any] | None = None

# Candidate paths for the optional external hosts configuration. Network
# topology (role -> host, default host, ssh user) is intentionally kept out of
# the repository; the operator supplies it via env var or one of these files.
_HOSTS_CONFIG_PATHS = [
    Path(os.getenv("AITBC_MCP_HOSTS_FILE", "")),
    Path.home() / ".aitbc" / "mcp-hosts.yaml",
    Path.home() / ".aitbc" / "mcp-hosts.json",
    Path("/etc/aitbc/mcp-hosts.yaml"),
    Path("/etc/aitbc/mcp-hosts.json"),
]


def _parse_hosts_file(path: Path) -> dict[str, Any] | None:
    """Load one MCP hosts config file, or None if missing/unreadable."""
    if not path or not path.name or not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            if path.suffix in (".yaml", ".yml"):
                try:
                    import yaml
                except ImportError:
                    return None
                try:
                    data = yaml.safe_load(f)
                except yaml.YAMLError as e:
                    # Normalize to ValueError so the outer handler below covers it
                    # (yaml is only bound on this branch, so it cannot appear in
                    # the outer except tuple).
                    raise ValueError(f"invalid YAML in {path}: {e}") from e
            else:
                data = json.load(f)
        if isinstance(data, dict):
            data["_ssh_user_explicit"] = "ssh_user" in data
        return data if data else None
    except (OSError, ValueError, TypeError) as e:
        sys.stderr.write(f"warning: could not load MCP hosts config from {path}: {e}\n")
        return None


def _hosts_config_from_env_or_paths() -> dict[str, Any]:
    """Resolve MCP host config from ``AITBC_MCP_HOSTS`` or filesystem paths."""
    env_hosts = os.getenv("AITBC_MCP_HOSTS", "").strip()
    if env_hosts:
        try:
            loaded = json.loads(env_hosts)
        except json.JSONDecodeError as e:
            raise ValueError(f"AITBC_MCP_HOSTS is not valid JSON: {e}") from e
        if isinstance(loaded, dict):
            loaded["_ssh_user_explicit"] = "ssh_user" in loaded
            return loaded
        return {}
    for path in _HOSTS_CONFIG_PATHS:
        data = _parse_hosts_file(path)
        if data:
            return data
    return {}


def _finalize_hosts_config(config: dict[str, Any]) -> dict[str, Any]:
    config.setdefault("roles", {})
    config.setdefault("default_host", os.getenv("AITBC_MCP_DEFAULT_HOST", ""))
    if "ssh_user" not in config:
        config["ssh_user"] = os.getenv("AITBC_MCP_SSH_USER", "")
    config.setdefault("_ssh_user_explicit", False)
    return config


def _load_hosts_config() -> dict[str, Any]:
    """Load role/host mapping from an external config file or env var.

    Search order:
    1. ``AITBC_MCP_HOSTS`` environment variable (JSON string).
    2. ``AITBC_MCP_HOSTS_FILE`` environment variable (path to JSON/YAML file).
    3. ``~/.aitbc/mcp-hosts.{yaml,json}``
    4. ``/etc/aitbc/mcp-hosts.{yaml,json}``

    Expected format (JSON or YAML):

    .. code-block:: yaml

        # ssh_user: leave unset on fleets whose ssh-config aliases already
        # carry the right User (e.g. `ssh node0` -> root via jump host).
        # Setting it to an unprivileged local user (e.g. `oib`) makes every
        # SSH-mode tool fail publickey auth — #2335.
        default_host: hub.example
        roles:
          hub: hub.example
          customer: node0.example
          shop: shop.example
          follower: shop.example
          customer2: hub1.example
          follower2: hub1.example
    """
    global _HOSTS_CONFIG
    if _HOSTS_CONFIG is not None:
        return _HOSTS_CONFIG

    _HOSTS_CONFIG = _finalize_hosts_config(_hosts_config_from_env_or_paths())
    return _HOSTS_CONFIG


def _role_hosts() -> dict[str, str]:
    """Return the role -> host mapping from the external configuration."""
    return _load_hosts_config().get("roles", {})


def _default_host() -> str:
    """Return the default host from the external configuration."""
    return _load_hosts_config().get("default_host", "")


def _ssh_user() -> str:
    """Return the SSH user from the external configuration."""
    return _load_hosts_config().get("ssh_user", "")


# Friendly site labels for the well-known roles in list_nodes. These are not
# network info and do not change host resolution.
_ROLE_SITES = {
    "hub": "hub/proposer node",
    "customer": "customer node",
    "customer2": "customer replica",
    "shop": "shop/follower node",
    "follower": "shop/follower node",
    "follower2": "follower/customer replica",
}

# Base SSH options: no interactive prompts, time out quickly. Host-key checking is
# handled per-host by _ssh_opts; new keys are never silently accepted unless the
# operator explicitly disables strict host-key checking.
SSH_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
]


def _known_hosts_file(host: str) -> Path | None:
    """Return the known_hosts file to use for ``host``.

    Resolution order:
    1. ``AITBC_MCP_SSH_KNOWN_HOSTS`` environment variable.
    2. ``known_hosts`` in the loaded hosts config (global or per-role).
    3. ``~/.ssh/known_hosts`` if it exists.
    4. ``/etc/ssh/ssh_known_hosts`` if it exists.

    Returns None when no known-hosts file can be located; callers should refuse the
    connection in strict mode rather than falling back to accept-new.
    """
    env_path = os.getenv("AITBC_MCP_SSH_KNOWN_HOSTS", "").strip()
    if env_path:
        path = Path(env_path).expanduser()
        return path if path.is_file() else None

    config = _load_hosts_config()
    roles = config.get("roles", {})
    role = _role_for_host(host)
    for key in (f"known_hosts_{role}", "known_hosts"):
        value = config.get(key)
        if value:
            path = Path(str(value)).expanduser()
            return path if path.is_file() else None
    for role_key, role_host in roles.items():
        if role_host == host and role_key:
            value = config.get(f"known_hosts_{role_key}")
            if value:
                path = Path(str(value)).expanduser()
                return path if path.is_file() else None

    candidates = [Path.home() / ".ssh" / "known_hosts", Path("/etc/ssh/ssh_known_hosts")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _ssh_strict() -> bool:
    """Return True unless the operator explicitly opts out of strict host-key checks."""
    return os.getenv("AITBC_MCP_SSH_STRICT", "true").lower() not in {"0", "false", "no", "off"}


# How long an idle multiplexed master stays up after the last session closes,
# so back-to-back tool calls keep reusing it without pinning it forever.
SSH_MUX_PERSIST = "10m"


def _ssh_mux_enabled() -> bool:
    """Return True unless the operator explicitly opts out of ssh connection reuse."""
    return os.getenv("AITBC_SSH_MUX", "1").lower() not in {"0", "false", "no", "off"}


def _ssh_mux_opts() -> list[str]:
    """ControlMaster/ControlPersist options so repeat calls share one session.

    ``ControlMaster=auto`` lets the first call to a host become the master and
    later calls ride the same TCP connection over a control socket, skipping
    the per-call handshake (and the PAM/systemd session each side would
    otherwise create). ``%C`` hashes the full connection tuple, so distinct
    user/host/port/jump combinations get distinct sockets in a short,
    unix-path-safe name. Stale sockets are handled by ssh itself: ``auto``
    replaces a dead master. Set ``AITBC_SSH_MUX=0`` to return to one
    connection per call.
    """
    if not _ssh_mux_enabled():
        return []
    control_path = Path.home() / ".ssh" / "aitbc-mcp-%C"
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPersist={SSH_MUX_PERSIST}",
        "-o",
        f"ControlPath={control_path}",
    ]


def _ssh_opts(host: str) -> list[str]:
    """Build SSH options for ``host`` using a managed known_hosts file.

    If strict host-key checking is enabled (default) and no known_hosts file is
    available, the returned options will cause the connection to fail instead of
    silently trusting a new key. Set ``AITBC_MCP_SSH_STRICT=false`` to re-enable
    the legacy ``accept-new`` behaviour only for bring-up/testing.
    """
    opts = list(SSH_OPTS)
    known_hosts = _known_hosts_file(host)
    if known_hosts:
        opts.extend(["-o", f"UserKnownHostsFile={known_hosts}"])
        opts.extend(["-o", "StrictHostKeyChecking=yes"])
    elif _ssh_strict():
        opts.extend(["-o", "StrictHostKeyChecking=yes"])
    else:
        opts.extend(["-o", "StrictHostKeyChecking=accept-new"])
    opts.extend(_ssh_mux_opts())
    return opts


def _role_for_host(host: str) -> str | None:
    """Infer the role name for ``host`` from the hosts config, if any."""
    roles = _role_hosts()
    for role, role_host in roles.items():
        if role_host == host:
            return role
    return None


# ``_aitbc_cli_path`` / ``AITBC_CLI`` live in aitbc_mcp_cli_helpers.py (the
# helpers module must not import this module — that was a circular import);
# both names are re-exported from the helpers import block below so
# ``from aitbc_mcp_server import AITBC_CLI`` keeps working.

# Logical service names accepted by ``aitbc http call``. The base URLs and
# ports live in the CLI, not the MCP server, so no local network topology is
# hardcoded here.
HTTP_SERVICE_NAMES = {
    "blockchain-rpc",
    "coordinator-api",
    "api-gateway",
    "market",
    "exchange",
    "wallet",
    "agent-coordinator",
    "gpu",
    "blockchain-explorer",
    "pool-hub",
    "blockchain-event-bridge",
    "monitoring",
    "trading",
    "governance",
    "ipfs",
    "whisper",
    "ffmpeg",
    "ollama",
}


def _normalize_http_service_name(service: str) -> str:
    """Normalize a service name, accepting both logical and systemd-style names.

    Allows callers to use either the logical name (e.g. 'blockchain-rpc') or
    the systemd unit name (e.g. 'aitbc-blockchain-rpc'), and also underscores
    instead of dashes.
    """
    service = service.lower().strip().replace("_", "-")
    if service.startswith("aitbc-"):
        service = service[6:]
    return service


# Percent-encoded bytes that decode to characters able to smuggle traversal
# or separators past a naive segment check (#2882).
_HTTP_PATH_DANGEROUS_ENCODINGS = ("%2e", "%2f", "%5c")


def _validate_http_path(path: str) -> str | None:
    """Return an error string when ``path`` is unsafe to append to a service base URL.

    ``aitbc http call`` deliberately lets a leading ``/`` escape the service
    mount prefix to the service origin (#2217), and the CLI only refuses
    absolute ``http(s)://`` paths. Through MCP that meant ``call_aitbc_http``
    (and every typed read tool interpolating a free-form id) could reach
    origin-rooted endpoints, ``..`` traversal, or ``?``/``#`` query and
    fragment injection on the named service — GET calls need no confirm
    (#2882). MCP paths are documented as relative to the service base, so a
    leading ``/`` is refused here even though the CLI permits it.
    """
    if not path or not path.strip():
        return "path must be a non-empty URL path relative to the service base"
    if path.startswith("/"):
        return "path must be relative to the service base (no leading '/')"
    if "?" in path or "#" in path:
        return "path must not contain '?' or '#' (query/fragment injection)"
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            return f"invalid path segment {segment!r} in {path!r}"
        seg_lower = segment.lower()
        if any(enc in seg_lower for enc in _HTTP_PATH_DANGEROUS_ENCODINGS):
            return f"percent-encoded traversal/separator in path segment {segment!r}"
        if any(ch.isspace() or ord(ch) < 0x20 for ch in segment):
            return f"whitespace/control character in path segment {segment!r}"
    return None


# Canonical wallet directory on live AITBC nodes.  Used as AITBC_WALLET_DIR for
# any CLI command that signs transactions or needs a wallet file.
DEFAULT_WALLET_DIR = "/var/lib/aitbc/wallets"


# Root for agent-created scratch space on the live nodes. Callers may point
# env/cwd only underneath it so a remote command cannot be redirected at
# /etc, /var/lib/aitbc, or another user's home.
SCRATCH_ROOT = "/var/tmp"  # nosec B108 # deliberate: env/cwd are restricted to underneath this root so remote commands cannot be redirected at /etc, /var/lib/aitbc or user homes.

# Upper bound for the ``stdin`` text the generic CLI tools forward to a remote
# command (#2441) — enough for fixture payloads and ``--password-stdin``
# answers, small enough that a runaway value cannot stall the ssh channel.
STDIN_MAX_LEN = 64 * 1024

# Environment names accepted through the generic CLI tools' ``env`` parameter:
# ``HOME`` plus non-secret ``AITBC_*`` names. The use case is scratch-wallet
# and scratch-data plays; credential-shaped names stay refused.
CLI_ENV_ALLOWED_EXACT = frozenset({"HOME"})
CLI_ENV_ALLOWED_PREFIX = "AITBC_"
CLI_ENV_FORBIDDEN_TOKENS = (
    "KEY",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "JWT",
    "MNEMONIC",
    "SEED",
    "PRIVATE",
    "CREDENTIAL",
)


def _is_scratch_path(value: str) -> bool:
    """True when ``value`` is ``/var/tmp`` itself or a path beneath it."""
    norm = os.path.normpath(value)
    return norm == SCRATCH_ROOT or norm.startswith(SCRATCH_ROOT + "/")


def _realpath_within(root_real: str, path_real: str) -> bool:
    return path_real == root_real or path_real.startswith(root_real + "/")


def _env_path_values(env: dict[str, str] | None) -> list[str]:
    """``env`` values that claim to be scratch paths.

    Only values lexically beneath ``SCRATCH_ROOT`` need the realpath check —
    tool-injected env like ``AITBC_WALLET_DIR=/var/lib/aitbc/wallets`` is
    trusted and legitimately lives outside the root, while scalar names carry
    plain strings and the secret-file vars are pinned to ``/etc/aitbc``.
    """
    return [
        value
        for name, value in (env or {}).items()
        if name not in CLI_ENV_SCALAR_NAMES
        and name not in CLI_ENV_SECRET_FILE_VARS
        and isinstance(value, str)
        and _is_scratch_path(value)
    ]


# #2498: ``_is_scratch_path`` is lexical — a symlink under /var/tmp pointing
# outside would let a remote ``cd``/env path escape the root. Remote commands
# therefore open with a realpath pre-flight that resolves every supplied path
# on the target and exits 3 when any leaves the resolved scratch root.
_CLI_PATH_GUARD = (
    "import os,sys\n"
    f"root=os.path.realpath({SCRATCH_ROOT!r})\n"
    "bad=[]\n"
    "for p in sys.argv[1:]:\n"
    "    r=os.path.realpath(p)\n"
    "    if not (r==root or r.startswith(root+'/')): bad.append(p+' -> '+r)\n"
    "if bad:\n"
    "    sys.stderr.write('scratch path escapes '+root+': '+'; '.join(bad)+'\\n')\n"
    "    sys.exit(3)\n"
)


def _scratch_guard_prefix(paths: list[str]) -> str:
    """Remote-shell prefix running the realpath guard before the command."""
    quoted = " ".join(shlex.quote(p) for p in paths)
    return f"python3 -c {shlex.quote(_CLI_PATH_GUARD)} {quoted} && "


def _scratch_escape_error(host: str, command: str, bad: list[str]) -> dict[str, Any]:
    return {
        "error": f"path resolves outside {SCRATCH_ROOT}/",
        "paths": bad,
        "host": host,
        "command": command,
        "returncode": -1,
        "stdout": "",
        "stderr": "",
    }


# AUDIT-PERIMETER-RESIDUAL-1 (#3082): ``wallet export``/``wallet backup``
# write key material to a caller-chosen ``--destination`` and
# ``confirm=true`` is model-controlled, so the bound lives at this one
# choke point every real run passes through — the generated wrappers and
# the generic ``run_aitbc_cli`` alike. Destinations must be absolute paths
# beneath ``AITBC_MCP_WALLET_BACKUP_ROOT`` (default the fleet's
# /var/backups/aitbc convention), must not already exist, and a missing
# --destination gets a timestamped default inside the root instead of the
# CLI's CWD-relative ``<wallet>_export.json`` — no arbitrary-path write,
# no overwrite of an existing file.
WALLET_BACKUP_ROOT = os.path.normpath(os.getenv("AITBC_MCP_WALLET_BACKUP_ROOT", "/var/backups/aitbc/wallets"))
_WALLET_KEYFILE_SUBCOMMANDS = frozenset({"export", "backup"})


def _wallet_keyfile_leaf(group: str, subcommand: str | list[str] | None, args: list[str] | None) -> str | None:
    """``"export"``/``"backup"`` when the effective command is a wallet
    key-file write, else None. ``args`` can wholly supply the subcommand
    path (``subcommand=None, args=["export"]``), mirroring the destructive
    classifier's effective-path construction."""
    if group != "wallet":
        return None
    tokens = _subcommand_tokens(subcommand)
    if not tokens:
        tokens = [str(a) for a in (args or []) if not _looks_like_option_token(str(a))]
    if tokens and tokens[0].lower() in _WALLET_KEYFILE_SUBCOMMANDS:
        return tokens[0].lower()
    return None


def _wallet_export_destinations(args: list[str] | None, options: dict[str, Any]) -> list[str]:
    """Every ``--destination`` value the built command would carry.

    Scans the subcommand option map (the ``options``/``subcommand_options``
    alias pair resolved by the caller) and ``args`` — Click reparses
    option-shaped positional tokens, so ``--destination=…`` can hide there.
    """
    dests: list[str] = []
    for key, value in (options or {}).items():
        if str(key).lstrip("-") != "destination":
            continue
        if isinstance(value, list):
            dests.extend(str(v) for v in value if v not in (None, ""))
        elif value not in (None, ""):
            dests.append(str(value))
    arg_tokens = [str(a) for a in (args or [])]
    for i, token in enumerate(arg_tokens):
        if token.startswith("--destination="):
            dests.append(token.split("=", 1)[1])
        elif token == "--destination" and i + 1 < len(arg_tokens):
            dests.append(arg_tokens[i + 1])
    return dests


def _wallet_backup_path_error(dest: str) -> str | None:
    """Lexical refusal reason for a wallet key-file destination, or None."""
    if not dest.startswith("/"):
        return f"destination must be an absolute path under {WALLET_BACKUP_ROOT}: {dest!r}"
    norm = os.path.normpath(dest)
    root = os.path.normpath(WALLET_BACKUP_ROOT)
    if norm == root or not norm.startswith(root + "/"):
        return f"destination must name a file under {WALLET_BACKUP_ROOT}: {dest!r}"
    return None


def _wallet_keyfile_base_name(*option_maps: dict[str, Any] | None) -> str:
    """Best-effort wallet name for the injected default filename."""
    for source in option_maps:
        for key in ("name", "wallet-name", "wallet_name"):
            value = (source or {}).get(key)
            if isinstance(value, str) and value:
                return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:64] or "wallet"
    return "wallet"


# Remote-shell pre-flight for wallet key-file destinations: resolves
# realpaths on the target (a symlink inside the backup root must not
# redirect the write), creates the root, and refuses existing targets —
# same contract as ``_CLI_PATH_GUARD`` for scratch paths (#2498).
_WALLET_DEST_GUARD = (
    "import os,sys\n"
    f"root={WALLET_BACKUP_ROOT!r}\n"
    "rr=os.path.realpath(root)\n"
    "os.makedirs(rr, mode=0o700, exist_ok=True)\n"
    "bad=[]\n"
    "for p in sys.argv[1:]:\n"
    "    r=os.path.realpath(p)\n"
    "    if not r.startswith(rr+'/'):\n"
    "        bad.append(p+' -> '+r)\n"
    "    elif os.path.lexists(r):\n"
    "        bad.append(p+' (already exists)')\n"
    "if bad:\n"
    "    sys.stderr.write('wallet key-file destination refused under '+rr+': '+'; '.join(bad)+'\\n')\n"
    "    sys.exit(3)\n"
)


def _wallet_dest_guard_prefix(paths: list[str]) -> str:
    """Remote-shell prefix running the realpath/existence guard first."""
    quoted = " ".join(shlex.quote(p) for p in paths)
    return f"python3 -c {shlex.quote(_WALLET_DEST_GUARD)} {quoted} && "


def _wallet_dest_local_check(host: str, dests: list[str]) -> dict[str, Any] | None:
    """In-process equivalent of ``_WALLET_DEST_GUARD`` for local-mode runs."""
    root_real = os.path.realpath(WALLET_BACKUP_ROOT)
    os.makedirs(root_real, mode=0o700, exist_ok=True)
    bad: list[str] = []
    for path in dests:
        resolved = os.path.realpath(path)
        if not resolved.startswith(root_real + "/"):
            bad.append(f"{path} -> {resolved}")
        elif os.path.lexists(resolved):
            bad.append(f"{path} (already exists)")
    if bad:
        return {
            "error": f"wallet key-file destination refused under {root_real}/",
            "paths": bad,
            "host": host,
            "command": "",
            "returncode": -1,
            "stdout": "",
            "stderr": "",
        }
    return None


# Secret-shaped names that are still allowed through ``env`` because their
# value is a *path to* a secret file, never the secret itself — the same
# exposure class as the ``--password-file`` option the generated tools already
# expose. ``AITBC_WALLET_PASSWORD_FILE`` is pinned beneath /etc/aitbc/, where
# operator-provisioned service secrets live, so a caller can point at a
# root-only password file it could never create itself (#2392: MCP/CLI-only
# play has no stdin and cannot stage node-side files, leaving encrypted-wallet
# legs unreachable).
CLI_ENV_SECRET_FILE_VARS = frozenset({"AITBC_WALLET_PASSWORD_FILE"})
CLI_ENV_SECRET_FILE_ROOT = "/etc/aitbc/"

# Non-secret scalar env names (#2441): values are plain strings (wallet names,
# public addresses), not paths, so they are exempt from the /var/tmp scratch
# rule. Key/password/token-shaped names stay refused — a trading API key
# resolves from the node's own /etc/aitbc env files or the masked ``--api-key``
# option, never through this channel.
CLI_ENV_SCALAR_NAMES = frozenset(
    {
        "SHOP_WALLET_ADDRESS",
        "AITBC_DEFAULT_WALLET",
        "AITBC_WALLET_NAME",
    }
)
CLI_ENV_SCALAR_MAX_LEN = 256
_CLI_ENV_SCALAR_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _validate_cli_env_scalar(name: str, value: Any) -> str | None:
    """Validate a scalar (non-path) env value for ``CLI_ENV_SCALAR_NAMES``."""
    if not isinstance(value, str) or not value or len(value) > CLI_ENV_SCALAR_MAX_LEN:
        return f"{name} must be a non-empty scalar value (max {CLI_ENV_SCALAR_MAX_LEN} chars)"
    if _CLI_ENV_SCALAR_BAD_CHARS.search(value):
        return f"{name} value must not contain control characters"
    return None


def _is_allowed_env_name(name: str) -> bool:
    if name in CLI_ENV_ALLOWED_EXACT:
        return True
    if name in CLI_ENV_SCALAR_NAMES:
        return True
    return name.startswith(CLI_ENV_ALLOWED_PREFIX) and not any(token in name for token in CLI_ENV_FORBIDDEN_TOKENS)


def _validate_cli_env(env: dict[str, str] | None) -> str | None:
    """Validate the generic tools' ``env`` parameter. Returns an error message or None."""
    if not env:
        return None
    for name, value in env.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return f"invalid environment variable name: {name!r}"
        if name in CLI_ENV_SECRET_FILE_VARS:
            norm = os.path.normpath(value) if isinstance(value, str) else ""
            if not norm.startswith(CLI_ENV_SECRET_FILE_ROOT):
                return (
                    f"{name} must name a file under {CLI_ENV_SECRET_FILE_ROOT}: {value!r} "
                    "(the value is a path to a provisioned secret file, not the secret)"
                )
            continue
        if name in CLI_ENV_SCALAR_NAMES:
            error = _validate_cli_env_scalar(name, value)
            if error:
                return error
            continue
        if not _is_allowed_env_name(name):
            return f"environment variable not allowed: {name!r} (allow-list: HOME, non-secret AITBC_* names, {sorted(CLI_ENV_SCALAR_NAMES)})"
        if not isinstance(value, str) or not _is_scratch_path(value):
            return f"environment value must be a path under {SCRATCH_ROOT}/: {name}={value!r}"
    return None


def _validate_cli_env_cwd(env: dict[str, str] | None, cwd: str | None) -> str | None:
    """Validate ``env`` and ``cwd`` together for the generic CLI tools."""
    error = _validate_cli_env(env)
    if error:
        return error
    if cwd is not None and not _is_scratch_path(cwd):
        return f"cwd must be a path under {SCRATCH_ROOT}/: {cwd!r}"
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Safe shape for an explicit host override: an ssh-config alias, hostname, IP
# literal, or optional ``user@`` prefix. Leading ``-`` and whitespace/``=`` are
# excluded so the value can never become an ssh option token in argv.
_HOST_PATTERN = re.compile(r"^(?:[A-Za-z0-9_.]+@)?[A-Za-z0-9_][A-Za-z0-9_.:\-]*$")


def _host_for_role(role: str | None, host: str | None = None) -> str:
    """Resolve the SSH host for a node role or an explicit host.

    ``role`` and ``host`` are mutually exclusive: passing both is refused so a
    caller can never silently land on a different node than the role intends.
    An unknown role is refused instead of falling through to be used as the
    ssh target itself. Explicit hosts are validated against ``_HOST_PATTERN``
    so a value cannot be parsed as an ssh option.
    """
    if host and role:
        raise ToolError("pass either role or host, not both")
    if host:
        if not _HOST_PATTERN.fullmatch(host):
            raise ToolError(f"invalid host override: {host!r}")
        return host
    if role:
        resolved = _role_hosts().get(role)
        if not resolved:
            raise ToolError(f"unknown role: {role}")
        return resolved
    return _default_host()


def _ssh_target(host: str) -> str:
    """Return the SSH destination for ``host``.

    A ``user@host`` argument overrides the ``User`` directive from ssh-config,
    which breaks fleet aliases that jump as ``root``. Only prefix when
    ``ssh_user`` is set in the hosts map file/``AITBC_MCP_HOSTS`` JSON, not
    when it is supplied only via ``AITBC_MCP_SSH_USER`` (Refs #2292).
    """
    if "@" in host:
        return host
    config = _load_hosts_config()
    user = config.get("ssh_user", "")
    if user and config.get("_ssh_user_explicit"):
        return f"{user}@{host}"
    return host


def _is_local_host(host: str) -> bool:
    """Return True when the target host is the machine the server runs on."""
    if LOCAL_MODE:
        return True
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return socket.gethostname() == host
    except OSError:
        return False


def _execution_context(host: str) -> dict[str, str]:
    """Describe where a command for ``host`` runs: local shell or SSH.

    Included in tool results so the operator can see the resolved SSH target
    (including the user) or ``local``, plus the execution mode, before a
    confirmed call runs.
    """
    base = {"host": host, "resolved_host": host, "role_used": _role_for_host(host)}
    if _is_local_host(host):
        return {**base, "target": "local", "mode": "local"}
    return {**base, "target": _ssh_target(host), "mode": "ssh"}


# MEM-LATENT-BOUNDS-1 (#3860): ``subprocess.run(capture_output=True)``
# buffered unbounded stdout/stderr — a runaway remote command could grow
# the MCP server's heap without limit (the scratch-read tool already caps
# at SCRATCH_READ_MAX_BYTES). #3889 moved the subprocess layer to temp-file
# redirect + capped read-back so the transient buffer is bounded too;
# captured streams are still truncated to a bounded head+tail before
# entering the result envelope; the JSON-parse path in _run_aitbc_cli is
# unaffected because an over-cap stream can no longer parse anyway.
# Env-overridable per deployment.
COMMAND_OUTPUT_MAX_BYTES = int(os.getenv("AITBC_MCP_OUTPUT_MAX_BYTES", str(4 * 1024 * 1024)))

_OUTPUT_TRUNCATION_MARKER = b"\n...[output truncated]...\n"


def _cap_output(text: Any, max_bytes: int | None = None) -> tuple[str, bool]:
    """Bound one captured stream to ``max_bytes`` keeping head and tail.

    Returns ``(text, truncated)``. Under the cap the text passes through
    unchanged; over it, the middle is replaced by a marker so log tails
    and error banners both survive. Truncation is measured on UTF-8 bytes
    and the result decodes with replacement chars, matching
    ``_decode_partial``. ``max_bytes`` defaults to the module constant at
    call time so tests/deployments can retune it.
    """
    limit = COMMAND_OUTPUT_MAX_BYTES if max_bytes is None else max_bytes
    if not text:
        return "", False
    data = text.encode("utf-8", errors="replace") if isinstance(text, str) else bytes(text)
    if len(data) <= limit:
        return data.decode("utf-8", errors="replace"), False
    budget = max(0, limit - len(_OUTPUT_TRUNCATION_MARKER))
    head_len = budget // 2
    tail_len = budget - head_len
    capped = data[:head_len] + _OUTPUT_TRUNCATION_MARKER + (data[-tail_len:] if tail_len else b"")
    return capped.decode("utf-8", errors="replace"), True


def _decode_partial(value: Any) -> str:
    """Decode captured subprocess output to text.

    ``TimeoutExpired.stdout``/``.stderr`` stay ``bytes`` even with
    ``text=True`` (the exception is raised before decoding); stringifying
    them via ``default=str`` would emit ``b'\\xe2…'`` garbage (SM-09).
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


# Lines of each stream scanned for error patterns when stamping ``ok`` — deep
# enough to cover banner/wrapper lines, shallow enough that log-content reads
# mentioning errors well into the body do not flip the flag.
_RESULT_SCAN_LINES = 15

# First-line failure markers for the SP-13 class: CLI commands that exit 0
# while reporting an error in the body.  Deliberately narrow — a false
# ``ok:false`` on a successful read is worse than a missed flag, so every
# pattern is an explicit failure phrase:
#   - ``(?:^|(?<!\d)\s)failed\b(?!\s*[:,]?\s*\d)`` needs whitespace/line-start
#     before ``failed`` (JSON keys like ``"failed": 0`` never match) and
#     refuses the statistic forms ``failed: 0`` / ``0 failed, 5 passed`` /
#     ``0 failed`` — a *count* of failures is data, "… failed: <reason>" is a
#     report;
#   - the credential pattern pins ``found`` so the clean auth-status line
#     "No stored credentials for environment …" does not match;
#   - ``No <n> found`` forms are skipped entirely ("No agents found" is a
#     legitimate empty-list result).
_ERROR_LINE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^Error\b",
        r"^Network error\b",
        r"(?:^|(?<!\d)\s)failed\b(?!\s*[:,]?\s*\d)",
        r"\bnot found\b",
        r"\bunavailable\b|\bunreachable\b|not available",
        r"Connection refused|\[Errno \d+\]",
        r"^No stored credential found",
        r"^Traceback \(most recent call last\)",
        "✗",
        r'"error"\s*:\s*"[^"]',
        r"^Usage:",
        r"No such command|Got unexpected extra",
    )
)


def _error_hint(result: dict[str, Any]) -> str | None:
    """First error-pattern line in the head of stdout/stderr, trimmed.

    Returns ``None`` when no pattern matches; used to stamp ``ok:false`` on
    exit-0-with-error results (SP-13 / SM-07).
    """
    for stream in ("stdout", "stderr"):
        for line in str(result.get(stream) or "").splitlines()[:_RESULT_SCAN_LINES]:
            stripped = line.strip()
            if stripped and any(p.search(stripped) for p in _ERROR_LINE_PATTERNS):
                return stripped[:200]
    return None


def _result_status(result: dict[str, Any]) -> dict[str, Any]:
    """Stamp the failure signal onto a command-result envelope.

    Every envelope carrying ``returncode`` gets ``ok`` and ``exit_code``:
    ``ok`` is ``returncode == 0`` *and* no error pattern in the first lines of
    stdout/stderr (exit-0-with-error, SP-13/SM-07).  When the pattern — not
    the return code — made ``ok`` false, ``error_hint`` names the line.
    """
    if "returncode" not in result:
        return result
    rc = result["returncode"]
    result["exit_code"] = rc
    hint = _error_hint(result)
    if rc != 0:
        result["ok"] = False
    elif hint is not None:
        result["ok"] = False
        result["error_hint"] = hint
    else:
        result["ok"] = True
    return result


def _timeout_result(
    context: dict[str, str],
    command: str,
    timeout: int,
    e: subprocess.TimeoutExpired,
    *,
    truncated: bool = False,
) -> dict[str, Any]:
    stderr_parts = [f"timeout after {timeout}s"]
    partial_err, err_trunc = _cap_output(_decode_partial(e.stderr))
    if partial_err.strip():
        stderr_parts.append(partial_err.strip())
    stdout, out_trunc = _cap_output(_decode_partial(e.stdout))
    result = {
        **context,
        "command": command,
        "returncode": -1,
        "timed_out": True,
        "stdout": stdout,
        "stderr": "\n".join(stderr_parts),
    }
    if out_trunc or err_trunc or truncated:
        result["output_truncated"] = True
    return result


_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _split_posix_prefix(command: str) -> tuple[dict[str, str], str | None, list[str]]:
    """Peel POSIX prefixes off a command string for a direct ``execvp``.

    Command strings may carry a ``cd <dir> &&`` working-directory clause
    followed by ``NAME=value`` environment assignments. The remote login
    shell interprets those prefixes; a local ``shlex.split`` + ``execvp``
    would treat ``cd`` or ``NAME=value`` as the program name, so the local
    branch of :func:`_run_remote` applies them as real child settings
    instead.

    Returns ``(env, cwd, argv)``.
    """
    argv = shlex.split(command)
    cwd: str | None = None
    env: dict[str, str] = {}
    if len(argv) >= 3 and argv[0] == "cd" and argv[2] == "&&":
        cwd = argv[1]
        argv = argv[3:]
    while argv and _ENV_ASSIGNMENT_RE.match(argv[0]):
        name, _, value = argv.pop(0).partition("=")
        env[name] = value
    return env, cwd, argv


def _read_capped(stream: Any, max_bytes: int | None = None) -> tuple[str, bool]:
    """Read a temp file back as ``(text, truncated)`` keeping head and tail.

    #3889: the subprocess layer now redirects stdout/stderr to unlinked temp
    files so a runaway command cannot grow the MCP server's heap before the
    envelope cap applies. Only ``max_bytes`` are read back — head half, tail
    half, ``_OUTPUT_TRUNCATION_MARKER`` between — matching ``_cap_output``'s
    shape so the retained-envelope cap stays the second layer.
    """
    limit = COMMAND_OUTPUT_MAX_BYTES if max_bytes is None else max_bytes
    size = os.fstat(stream.fileno()).st_size
    stream.seek(0)
    if size <= limit:
        return stream.read().decode("utf-8", errors="replace"), False
    budget = max(0, limit - len(_OUTPUT_TRUNCATION_MARKER))
    head_len = budget // 2
    tail_len = budget - head_len
    head = stream.read(head_len)
    stream.seek(max(0, size - tail_len) if tail_len else size)
    tail = stream.read(tail_len) if tail_len else b""
    return (head + _OUTPUT_TRUNCATION_MARKER + tail).decode("utf-8", errors="replace"), True


def _run_captured(cmd: list[str], run_kwargs: dict[str, Any]) -> tuple[subprocess.CompletedProcess, bool]:
    """``subprocess.run`` with stdout/stderr redirected to temp files (#3889).

    Returns ``(CompletedProcess, output_truncated)``. On the file path the
    child's full output never enters the heap: ``.stdout``/``.stderr`` are
    populated with the capped head+tail text and the truncation flag is set.
    When the callee returns captured text directly (e.g. tests stubbing
    ``subprocess.run``), the flag is False and ``_cap_output`` in
    ``_command_result`` remains the capping layer. On ``TimeoutExpired`` the
    temp files still hold the partial output — it is read back (capped) onto
    the exception so ``_timeout_result`` keeps its SM-09 partial-output
    behaviour; exception-supplied partials are never overwritten.
    """
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        try:
            res = subprocess.run(cmd, stdout=out_f, stderr=err_f, **run_kwargs)
        except subprocess.TimeoutExpired as e:
            out_text, out_trunc = _read_capped(out_f)
            err_text, err_trunc = _read_capped(err_f)
            if out_text:
                e.output = out_text
            if err_text:
                e.stderr = err_text
            e.output_truncated = out_trunc or err_trunc
            raise
        if res.stdout is None and res.stderr is None:
            res.stdout, out_trunc = _read_capped(out_f)
            res.stderr, err_trunc = _read_capped(err_f)
            return res, out_trunc or err_trunc
        return res, False


def _command_result(
    context: dict[str, str],
    command: str,
    returncode: int,
    stdout: Any,
    stderr: Any,
    *,
    truncated: bool | None = None,
) -> dict[str, Any]:
    """Build a capped command-result envelope and stamp its status.

    Both ``_run_remote`` branches funnel through here so the output cap
    (#3860) and ``_result_status`` stamping apply identically to local and
    ssh executions — and so ``_run_remote`` stays under the C901 ceiling.
    ``truncated`` carries the subprocess-layer flag (#3889); ``None`` lets
    ``_cap_output`` decide (stubbed/direct callers).
    """
    capped_out, out_trunc = _cap_output(stdout)
    capped_err, err_trunc = _cap_output(stderr)
    result = {
        **context,
        "command": command,
        "returncode": returncode,
        "stdout": capped_out,
        "stderr": capped_err,
    }
    is_truncated = out_trunc or err_trunc or bool(truncated)
    if is_truncated:
        result["output_truncated"] = True
    return _result_status(result)


def _stdin_run_kwargs(stdin_text: str | None) -> dict[str, Any]:
    """``subprocess.run`` kwargs selecting how the child's stdin is fed.

    ``None`` keeps the historical ``DEVNULL`` detach — the MCP server speaks
    the stdio protocol on its own stdin, so a CLI child must never inherit
    it. A string is piped to the child; for ``ssh`` that stdin is forwarded
    to the remote command's stdin.
    """
    if stdin_text is None:
        return {"stdin": subprocess.DEVNULL}
    return {"input": stdin_text}


def _run_remote(host: str, command: str, timeout: int = 60, stdin_text: str | None = None) -> dict[str, Any]:
    """Run a single command on an AITBC host, using a local shell when possible.

    ``stdin_text`` is fed to the remote command's stdin (ssh forwards its own
    stdin to the remote side; the local branch passes it to ``execvp``). The
    content is never echoed into the result envelope — it may carry
    ``--password-stdin`` material.
    """
    context = _execution_context(host)
    if context["mode"] == "local":
        env, cwd, argv = _split_posix_prefix(command)
        child_env = None
        if env:
            child_env = {**os.environ, **env}
        try:
            res, output_truncated = _run_captured(
                argv,
                {
                    "timeout": timeout,
                    "shell": False,
                    "env": child_env,
                    "cwd": cwd,
                    **_stdin_run_kwargs(stdin_text),
                },
            )
            return _command_result(context, command, res.returncode, res.stdout, res.stderr, truncated=output_truncated)
        except subprocess.TimeoutExpired as e:
            return _result_status(
                _timeout_result(context, command, timeout, e, truncated=getattr(e, "output_truncated", False))
            )
        except FileNotFoundError as e:
            return _result_status(
                {
                    **context,
                    "command": command,
                    "returncode": -1,
                    "stdout": "",
                    "stderr": f"command not found: {e.filename}",
                }
            )
        except OSError as e:
            # #2505: E2BIG and friends must surface as an error envelope,
            # not propagate out of the tool.
            return _result_status(
                {
                    **context,
                    "command": command,
                    "returncode": -1,
                    "stdout": "",
                    "stderr": f"failed to execute command: {e}",
                }
            )

    cmd = ["ssh"] + _ssh_opts(host) + [context["target"], "--", command]
    try:
        res, output_truncated = _run_captured(cmd, {"timeout": timeout, **_stdin_run_kwargs(stdin_text)})
        return _command_result(context, command, res.returncode, res.stdout, res.stderr, truncated=output_truncated)
    except subprocess.TimeoutExpired as e:
        return _result_status(_timeout_result(context, command, timeout, e, truncated=getattr(e, "output_truncated", False)))
    except FileNotFoundError:
        return _result_status(
            {
                **context,
                "command": command,
                "returncode": -1,
                "stdout": "",
                "stderr": "ssh not found on MCP host",
            }
        )
    except OSError as e:
        return _result_status(
            {
                **context,
                "command": command,
                "returncode": -1,
                "stdout": "",
                "stderr": f"failed to execute command: {e}",
            }
        )


def _json(result: Any) -> str:
    """Serialize a result to a pretty-printed JSON string.

    Envelope convention: a top-level ``"error"`` key means the call failed, so
    ``ok`` is stamped ``False`` when the caller did not set it; a ``dry_run``
    envelope is a well-formed preview and gets ``ok: true``.  Command-result
    envelopes carry ``ok``/``exit_code``/``timed_out`` from
    :func:`_result_status`.

    Every tool module returns through here, so this is where echoed command
    lines are masked (MCP-ECHO-1): :func:`aitbc_mcp_mask.mask_envelope`
    works on a copy and never sees the argv that was executed.
    """
    if isinstance(result, dict) and "ok" not in result:
        if "error" in result:
            result["ok"] = False
        elif result.get("dry_run"):
            result["ok"] = True
    return json.dumps(mask_envelope(result), indent=2, default=str)


def _safe_command(command: str) -> tuple[bool, list[str]]:
    """Parse and validate a command string.  Returns (ok, tokens)."""
    try:
        tokens = shlex.split(command)
    except ValueError as e:
        return False, [f"invalid shell quoting: {e}"]
    for token in tokens:
        if re.search(r"[;&|<>$`\\!\n\r]", token):
            return False, [f"disallowed shell metacharacter in token: {token}"]
    return True, tokens


# ---------------------------------------------------------------------------
# AITBC CLI/HTTP pivot runners and dry-run/confirm helpers
# (command building and destructive/read-only classification live in
# aitbc_mcp_cli_helpers.py, re-exported below)
# ---------------------------------------------------------------------------


def _prepare_wallet_keyfile_dests(
    host: str,
    group: str,
    subcommand: str | list[str] | None,
    args: list[str] | None,
    options: dict[str, Any] | None,
    group_options: dict[str, Any] | None,
    subcommand_options: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[str] | None, dict[str, Any] | None]:
    """Bound the key-file destination for wallet export/backup commands (#3082).

    Returns ``(subcommand_options, destinations, refusal)``: the option map
    to hand the command builder (``subcommand_options`` unchanged when the
    command writes no key file), the destination list the run-time guard
    must check, and a refusal dict when a caller-supplied destination
    escapes the backup root — in which case nothing may run.
    """
    keyfile_leaf = _wallet_keyfile_leaf(group, subcommand, args)
    if keyfile_leaf is None:
        return subcommand_options, None, None
    # The builder treats ``options`` as an alias for ``subcommand_options``
    # (subcommand_options wins when both are given) — mirror that merge.
    eff = dict(subcommand_options) if subcommand_options else dict(options or {})
    wallet_dests = _wallet_export_destinations(args, eff)
    for dest in wallet_dests:
        if error := _wallet_backup_path_error(dest):
            return (
                None,
                None,
                {
                    "error": error,
                    "host": host,
                    "command": "",
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "",
                },
            )
    if not wallet_dests:
        base = _wallet_keyfile_base_name(eff, group_options)
        eff["destination"] = f"{WALLET_BACKUP_ROOT}/{base}-{keyfile_leaf}-{int(time.time())}.json"
        wallet_dests = [eff["destination"]]
    return eff, wallet_dests, None


# ---------------------------------------------------------------------------
# Raw-command-string variant of the #3082 bound (#4149)
#
# ``run_aitbc_command`` takes a verbatim ``aitbc ...`` argv and runs it through
# ``_run_remote`` — it never sees the group/subcommand/options structure
# ``_run_aitbc_cli`` enforces, so ``wallet export --destination=<any path>``
# slipped the key-file bound entirely. The helpers below recover enough of
# that structure from the token list to apply the same bound: the wallet
# group's own option arity is small and fixed, so the leaf can be located
# without a full Click parse.
# ---------------------------------------------------------------------------

# Tokens that consume the NEXT token as their value, per position. Anything
# else dash-prefixed is treated as a flag — an unknown option makes Click
# fail the command anyway, so over-skipping cannot smuggle a leaf past.
_GLOBAL_VALUE_OPTIONS = frozenset({"--url", "--api-key", "--chain-id", "--output"})
_WALLET_GROUP_VALUE_OPTIONS = frozenset({"--wallet-name", "--wallet-path", "--chain-id"})
_WALLET_NAME_OPTION_KEYS = ("--wallet-name", "--wallet_name", "--name")


def _skip_option_tokens(tokens: list[str], start: int, value_options: frozenset[str]) -> int:
    """Index of the first positional token at/after ``start``.

    ``--opt=value`` is one token; a bare ``--opt`` in ``value_options``
    consumes the following token. Other dash-prefixed tokens are treated as
    flags (Click rejects genuinely unknown options before the body runs).
    """
    i = start
    while i < len(tokens):
        token = tokens[i]
        if token in value_options:
            i += 2
        elif token.startswith("--") and "=" in token:
            i += 1
        elif token.startswith("-") and token != "-":
            i += 1
        else:
            break
    return i


def _wallet_keyfile_leaf_in_tokens(tokens: list[str]) -> str | None:
    """``"export"``/``"backup"`` when a raw aitbc argv selects the wallet
    key-file leaf, else None. Mirrors ``_wallet_keyfile_leaf`` for the
    command-string path: first positional must be ``wallet``, then the
    first positional after the group's own options is the leaf."""
    i = _skip_option_tokens(tokens, 0, _GLOBAL_VALUE_OPTIONS)
    if i >= len(tokens) or tokens[i] != "wallet":
        return None
    i = _skip_option_tokens(tokens, i + 1, _WALLET_GROUP_VALUE_OPTIONS)
    if i < len(tokens) and tokens[i].lower() in _WALLET_KEYFILE_SUBCOMMANDS:
        return tokens[i].lower()
    return None


def _wallet_keyfile_base_name_in_tokens(tokens: list[str]) -> str:
    """Best-effort wallet name for the injected default filename."""
    value: str | None = None
    for i, token in enumerate(tokens):
        for key in _WALLET_NAME_OPTION_KEYS:
            if token == key and i + 1 < len(tokens):
                value = tokens[i + 1]
            elif token.startswith(key + "="):
                value = token.split("=", 1)[1]
    if value:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:64] or "wallet"
    return "wallet"


def _prepare_wallet_keyfile_tokens(
    host: str,
    tokens: list[str],
) -> tuple[list[str], list[str] | None, dict[str, Any] | None]:
    """Apply the #3082 bound to a raw aitbc argv (#4149).

    Returns ``(tokens, destinations, refusal)``: tokens possibly with an
    injected ``--destination=`` inside the backup root, the destination
    list the run-time guard must check, and a refusal dict when a
    caller-supplied destination escapes the root — in which case nothing
    may run. Non-wallet-keyfile commands pass through untouched.
    """
    leaf = _wallet_keyfile_leaf_in_tokens(tokens)
    if leaf is None:
        return tokens, None, None
    dests = _wallet_export_destinations(tokens, {})
    for dest in dests:
        if error := _wallet_backup_path_error(dest):
            return (
                tokens,
                None,
                {
                    "error": error,
                    "host": host,
                    "command": "",
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "",
                },
            )
    if not dests:
        base = _wallet_keyfile_base_name_in_tokens(tokens)
        injected = f"{WALLET_BACKUP_ROOT}/{base}-{leaf}-{int(time.time())}.json"
        tokens = [*tokens, f"--destination={injected}"]
        dests = [injected]
    return tokens, dests, None


def _apply_wallet_dest_guard(host: str, wallet_dests: list[str] | None, command: str) -> tuple[str, dict[str, Any] | None]:
    """Run-time bound for wallet key-file destinations (#3082).

    Local execution refuses when the resolved path escapes the backup root;
    remote execution prepends a shell pre-flight that re-checks the bound on
    the target before the CLI runs. Returns ``(command, refusal)``.
    """
    if wallet_dests is None:
        return command, None
    if _execution_context(host)["mode"] == "local":
        refused = _wallet_dest_local_check(host, wallet_dests)
        if refused is not None:
            return command, refused
    else:
        command = _wallet_dest_guard_prefix(wallet_dests) + command
    return command, None


def _run_aitbc_cli(
    host: str,
    group: str,
    subcommand: str | list[str] | None,
    args: list[str] | None,
    options: dict[str, Any] | None,
    output_format: str = "json",
    timeout: int = 120,
    *,
    group_options: dict[str, Any] | None = None,
    subcommand_options: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    """Run an aitbc CLI subcommand on a remote host and optionally parse JSON."""
    sub_opts, wallet_dests, refused = _prepare_wallet_keyfile_dests(
        host, group, subcommand, args, options, group_options, subcommand_options
    )
    if refused is not None:
        return refused
    command = _build_aitbc_cli_command(
        group,
        subcommand,
        args,
        options,
        output_format,
        group_options=group_options,
        subcommand_options=sub_opts,
        env=env,
        cwd=cwd,
    )
    command, refused = _apply_wallet_dest_guard(host, wallet_dests, command)
    if refused is not None:
        return refused
    # #2498: cwd/env values passed the lexical scratch check, but a symlink
    # under /var/tmp could still redirect them outside the root. Resolve
    # realpaths on the target: refuse locally, prepend a remote pre-flight.
    guard_paths = ([cwd] if cwd else []) + _env_path_values(env)
    if guard_paths:
        if _execution_context(host)["mode"] == "local":
            root_real = os.path.realpath(SCRATCH_ROOT)
            bad = [p for p in guard_paths if not _realpath_within(root_real, os.path.realpath(p))]
            if bad:
                return _scratch_escape_error(host, command, bad)
        else:
            command = _scratch_guard_prefix(guard_paths) + command
    if stdin_text is None:
        result = _run_remote(host, command, timeout)
    else:
        result = _run_remote(host, command, timeout, stdin_text=stdin_text)
    if output_format == "json" and result.get("returncode") == 0:
        try:
            result["json"] = json.loads(result["stdout"])
        except json.JSONDecodeError:
            pass
    return result


def _aitbc_cli_read_tool(
    role: str | None,
    host: str | None,
    group: str,
    subcommand: str | list[str] | None = None,
    args: list[str] | None = None,
    options: dict[str, Any] | None = None,
    timeout: int = 120,
    *,
    group_options: dict[str, Any] | None = None,
    subcommand_options: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> str:
    """Helper for read-only aitbc CLI tools."""
    target = _host_for_role(role, host)
    if group not in ALL_AITBC_GROUPS:
        return _json(
            {
                "error": f"unknown aitbc group: {group}",
                "allowed_groups": sorted(ALL_AITBC_GROUPS),
            }
        )
    # A read_only_hint tool has no confirm gate, so mutation-looking option
    # names (``--send``, ``--force`` ...) must be refused outright — the same
    # heuristic run_aitbc_cli uses to force confirmation (#2883).
    if _options_suggest_mutation(options, group_options, subcommand_options):
        return _json(
            {
                "error": "options suggest a mutating operation",
                "note": "read-only tools refuse mutation-looking options; use run_aitbc_cli with dry_run=false and confirm=true.",
            }
        )
    # #4179: ``args`` render as bare tokens after the subcommand path, so an
    # option-shaped element (``--explorer-url=…``) is reparsed by Click as a
    # flag — the same smuggle ``_is_aitbc_subcommand_read_only`` refuses for
    # read_aitbc_cli (#2790). Option *values* are safe (``--key=value`` is a
    # single token); only bare positional tokens can become flags.
    smuggled = [str(a) for a in (args or []) if _looks_like_option_token(str(a))]
    if smuggled:
        return _json(
            {
                "error": "positional arguments must not look like options",
                "offending": smuggled,
                "note": "read-only tools refuse option-shaped positional values; use run_aitbc_cli with dry_run=false and confirm=true.",
            }
        )
    return _json(
        _run_aitbc_cli(
            target,
            group,
            subcommand,
            args,
            options,
            "json",
            timeout,
            group_options=group_options,
            subcommand_options=subcommand_options,
            env=env,
            cwd=cwd,
        )
    )


# Seconds of headroom the SSH subprocess budget gets over the remote CLI's
# own --timeout, so the CLI can print its timeout error before being killed.
_REMOTE_CLI_TIMEOUT_MARGIN = 10


def _run_http(
    host: str,
    service: str,
    path: str,
    method: str = "GET",
    params: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
    auth: str = "none",
    auth_env: str = "/etc/aitbc/aitbc-coordinator-api.env",
    expect_status: list[int] | None = None,
    body_stdin: bool = False,
) -> dict[str, Any]:
    """Call an AITBC HTTP endpoint on a remote node via the ``aitbc http`` CLI.

    The actual base URLs and service ports live in the CLI so the MCP server
    does not carry local network topology.
    """
    service = _normalize_http_service_name(service)
    if service not in HTTP_SERVICE_NAMES:
        return {
            "error": f"unknown HTTP service: {service}",
            "known_services": sorted(HTTP_SERVICE_NAMES),
        }
    if path_error := _validate_http_path(path):
        return {"error": f"invalid http path: {path_error}"}

    options: dict[str, Any] = {"method": method.upper(), "timeout": str(timeout)}
    if params:
        options["params"] = json.dumps(params, default=str)
    stdin_text: str | None = None
    if body:
        if body_stdin:
            # #4168: --body-stdin keeps the request body off the remote
            # command line (and out of `ps`/transcripts); the CLI reads the
            # JSON object from stdin instead.
            options["body-stdin"] = None
            stdin_text = json.dumps(body, default=str)
        else:
            options["body"] = json.dumps(body, default=str)
    if auth in ("miner", "rpc", "trading", "gpu"):
        options["auth"] = auth
    if auth == "miner" and auth_env is not None:
        # --auth-env selects the remote env file MINER_API_KEYS is sourced
        # from; other auth kinds resolve their key from CLI config (#4152).
        options["auth-env"] = auth_env
    if expect_status:
        options["expect-status"] = [str(s) for s in expect_status]

    # The CLI's --timeout and the SSH subprocess budget are not the same
    # clock: give the subprocess a few seconds of margin so the remote CLI's
    # own timeout message reaches the caller instead of a bare kill (#4167).
    return _run_aitbc_cli(
        host,
        "http",
        "call",
        [service, path],
        options,
        output_format="json",
        timeout=timeout + _REMOTE_CLI_TIMEOUT_MARGIN,
        stdin_text=stdin_text,
    )


def _http_dry_run_command(
    service: str,
    path: str,
    method: str,
    params: dict[str, str] | None,
    body: dict[str, Any] | None,
    auth: str,
    expect_status: list[int] | None = None,
) -> str:
    """Build the representative CLI command shown in dry-run responses."""
    options: dict[str, Any] = {"method": method.upper()}
    if params:
        options["params"] = json.dumps(params, default=str)
    if body:
        options["body"] = json.dumps(body, default=str)
    if auth in ("miner", "rpc", "trading", "gpu"):
        options["auth"] = auth
    if expect_status:
        options["expect-status"] = [str(s) for s in expect_status]
    return _build_aitbc_cli_command(
        "http",
        "call",
        [service, path],
        options,
        output_format="json",
    )


def _http_read_tool(
    role: str | None,
    host: str | None,
    service: str,
    path: str,
    params: dict[str, str] | None = None,
    timeout: int = 30,
    auth: str = "none",
) -> str:
    """Helper for read-only HTTP tools."""
    target = _host_for_role(role, host)
    service = _normalize_http_service_name(service)
    if service not in HTTP_SERVICE_NAMES:
        return _json(
            {
                "error": f"unknown HTTP service: {service}",
                "known_services": sorted(HTTP_SERVICE_NAMES),
            }
        )
    return _json(_run_http(target, service, path, "GET", params, None, timeout, auth=auth))


def _build_dry_run(message: str, real_command: str, host: str | None = None) -> dict[str, Any]:
    """Build the dry-run response for ``real_command``.

    When ``host`` is given the response names where a confirmed call would
    run: the SSH target (including the user) or ``local``, plus the execution
    mode.
    """
    result: dict[str, Any] = {"dry_run": True}
    if host is not None:
        result.update(_execution_context(host))
    result["command"] = real_command
    result["note"] = message
    return result


def _require_confirm(
    dry_run: bool,
    confirm: bool,
    command: str,
    host: str | None = None,
) -> dict[str, Any] | None:
    """Return an error response if the user did not confirm a real run."""
    if dry_run:
        return _build_dry_run(
            "This is a dry run. Set dry_run=false and confirm=true to execute.",
            command,
            host=host,
        )
    if not confirm:
        result: dict[str, Any] = {
            "error": "Confirmation required",
            "command": command,
            "note": "This is a destructive action. Pass dry_run=false and confirm=true to execute.",
        }
        if host is not None:
            result.update(_execution_context(host))
        return result
    return None


# ---------------------------------------------------------------------------
# Additional typed CLI tools from the companion module
# ---------------------------------------------------------------------------

# When this file is executed as a script the module is named __main__.  The
# companion modules do ``from aitbc_mcp_server import mcp``; register the
# __main__ module under its real name so they import the same mcp instance and
# tools are registered on the server that is actually started.
if __name__ == "__main__":
    sys.modules["aitbc_mcp_server"] = sys.modules["__main__"]
# re-exports moved helpers as mcp_server.<name>

from aitbc_mcp_cli_helpers import (  # noqa: F401
    AITBC_CLI,
    ALL_AITBC_GROUPS,
    DESTRUCTIVE_AITBC_PATHS,
    DESTRUCTIVE_AITBC_SUBCOMMANDS,
    _CURATED_ONLY_AITBC_GROUPS,
    _DESTRUCTIVE_PATH_TOKENS,
    _aitbc_cli_path,
    _GENERATED_DESTRUCTIVE_PATH_TOKENS,
    _READ_ONLY_PATH_TOKENS,
    _append_cli_option_tokens,
    _build_aitbc_cli_command,
    _build_env_prefix,
    _collect_options,
    _is_aitbc_subcommand_destructive,
    _is_aitbc_subcommand_read_only,
    _looks_like_option_token,
    _option_key_suggests_mutation,
    _options_suggest_mutation,
    _safe_option_key,
    _split_path_tokens,
    _subcommand_tokens,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_node_tools import (  # noqa: F401
    list_nodes,
    node_status,
    get_service_health,
    get_chain_height,
    get_block,
    get_trigger_status,
    list_rebalance_triggers,
    list_cron_jobs,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_control_tools import (  # noqa: F401
    start_node,
    stop_node,
    restart_node,
    run_cron_job,
    run_aitbc_command,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_cli_pivot_tools import (  # noqa: F401
    run_aitbc_cli,
    read_aitbc_cli,
    list_aitbc_cli_group,
    get_aitbc_version,
    get_auth_status,
    list_wallets,
    get_wallet_balance,
    list_wallet_transactions,
    list_ai_jobs,
    get_ai_job_status,
    get_ai_job_results,
    list_market_offers,
    get_market_status,
    list_aitbc_node_config,
    get_node_info,
    list_accounts,
    get_account,
    get_bond_status,
    list_pending_transactions,
    get_transaction_status,
    search_transactions,
    get_service_logs,
    get_service_status,
    get_systemd_unit,
    get_systemd_show,
    get_remote_file,
    restart_service,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_ops_tools import (  # noqa: F401
    check_aitbc_system_health,
    list_aitbc_ipfs_pins,
    get_aitbc_agent_status,
    get_aitbc_agent_inbox,
    get_aitbc_dashboard_customer,
    get_aitbc_dashboard_shop,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_http_tools import (  # noqa: F401
    call_aitbc_http,
    get_blockchain_info,
    get_blockchain_head,
    list_blocks,
    get_block_info,
    get_account_info,
    get_transaction_info,
    get_mempool,
    get_network_info,
    get_blockchain_status,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_mutating_tools import (  # noqa: F401
    submit_ai_job,
    pay_for_ai_job,
    manage_ai_job,
    get_zk_refund_sweep_candidates,
    run_zk_refund_sweep,
    send_aitbc_transaction,
    send_aitbc_from_env_key,
    create_performance_bond,
    stake_aitbc,
    unstake_aitbc,
)
# re-exports moved tools as mcp_server.<name>

from aitbc_mcp_chain_tools import (  # noqa: F401
    query_blockchain_transactions,
    get_account_balance,
    reconcile_account_balance,
    get_account_state_snapshot,
    get_account_state_delta,
    get_genesis_allocations,
    get_sync_config,
    list_chains,
    get_consensus_status,
    list_validators,
    get_staking_info,
    get_bond,
    list_provider_bonds,
    get_bridge_transfer,
    list_pending_bridge_transfers,
    get_cross_chain_rates,
    get_cross_chain_pools,
    list_gpus,
    get_gpu_info,
    list_ai_jobs_onchain,
    get_ai_job_onchain,
    get_escrow_state,
    list_islands,
    get_island,
)
# registers more CLI tools

import aitbc_mcp_cli_tools  # noqa: F401

# registers auto-generated CLI tools
import aitbc_mcp_cli_tools_generated  # noqa: F401

# registers market CLI tools
import aitbc_mcp_cli_tools_market  # noqa: F401

# re-exported; registers /var/tmp scratch-file tool (#2441)
from aitbc_mcp_scratch_tools import aitbc_scratch_file  # noqa: F401
# registers more RPC tools

# ---------------------------------------------------------------------------
# Additional typed RPC tools from the companion module
# ---------------------------------------------------------------------------

import aitbc_mcp_rpc_tools  # noqa: F401
# registers ZK tools

# ---------------------------------------------------------------------------
# Additional typed ZK tools from the companion module
# ---------------------------------------------------------------------------

import aitbc_mcp_zk_tools  # noqa: F401
# registers governance tools

# ---------------------------------------------------------------------------
# Additional typed governance tools from the companion module
# ---------------------------------------------------------------------------

import aitbc_mcp_governance_tools  # noqa: F401
# registers liquidity tools

# ---------------------------------------------------------------------------
# Additional typed liquidity-pool tools from the companion module
# ---------------------------------------------------------------------------

import aitbc_mcp_liquidity_tools  # noqa: F401


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
