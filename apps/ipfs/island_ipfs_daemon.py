#!/usr/bin/env python3
"""Private island IPFS daemon wrapper.

Runs a Kubo IPFS node that is member of a private swarm (using a swarm.key).
Only peers that share the same swarm key can connect, so the island's IPFS
storage is gated to paying members that received the key from the coordinator.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

# systemd runs this as a bare script with no PYTHONPATH, and `aitbc` is not
# installed into the venv, so the repo root has to go on the path before the
# imports below. Derived from __file__ rather than hardcoded, so a checkout
# somewhere other than the deployment path still works. The script's own
# directory is already sys.path[0] when this runs as a script, but not when it
# is loaded by path -- importlib.util.spec_from_file_location does not add it --
# so `kubo_log` gets an entry of its own rather than relying on that.
_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[2]))
sys.path.insert(0, str(_HERE.parent))

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.utils.env import subprocess_env  # noqa: E402
from kubo_log import forward_child_output  # noqa: E402

configure_logging(level="INFO", service_name="island-ipfs", to_file=True)
logger = get_logger(__name__)


def _ipfs_bin() -> str:
    return os.environ.get("IPFS_BIN", "/usr/local/bin/ipfs")


def _run(cmd: list[str], env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    # #4066: GOLOG_* tunes Kubo's own logging — pass it through like IPFS_*.
    proc_env = subprocess_env(include_prefixes=("IPFS_", "GOLOG_"))
    if env:
        proc_env.update(env)
    try:
        return subprocess.run(cmd, env=proc_env, check=check, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        # #4064: capture_output swallowed Kubo's stderr — a failed `ipfs
        # init` (disk full, permissions) used to surface as a bare
        # CalledProcessError traceback with the actual cause invisible.
        detail = (e.stderr or e.stdout or "").strip()
        logger.error("`%s` failed with rc=%s: %s", cmd[0], e.returncode, detail or "(no output)")
        raise


# Island identifiers become a path component under AITBC_DATA_DIR. Anything
# outside this allowlist — separators, dots-only names, '..' — could escape
# the repo root, so it is rejected before it ever reaches a path (#1451).
_ISLAND_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_island_id(island_id: str) -> None:
    if not _ISLAND_ID_RE.match(island_id):
        raise ValueError(f"invalid island id {island_id!r}: must match {_ISLAND_ID_RE.pattern}")


def _repo_path(island_id: str) -> Path:
    _validate_island_id(island_id)
    data_dir = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))
    return data_dir / "ipfs-island" / island_id


def _resolve_repo_arg(repo_arg: str, island_id: str) -> Path:
    """Resolve ``--repo``/``ISLAND_IPFS_REPO`` against the island identity.

    IPFS-DAEMON-1 (#1670): an unvalidated ``--repo`` let the unit init a
    Kubo repo and rewrite its config at any path the service user can
    write. The flag remains for ``AITBC_DATA_DIR`` overrides, but the
    resolved path must equal the island-derived repo path — anything else
    is refused before ``ipfs init`` or the config rewrite runs.
    """
    expected = _repo_path(island_id).resolve()
    given = Path(repo_arg).expanduser().resolve()
    if given != expected:
        raise ValueError(
            f"--repo {repo_arg!r} does not match the island repo path {expected}; "
            "the island daemon only runs against <AITBC_DATA_DIR>/ipfs-island/<island-id>"
        )
    return given


def _init_repo(repo: Path) -> int | None:
    """Init the Kubo repo if needed; returns an exit code on failure.

    #4064: a failed ``ipfs init`` is a provisioning error like the other
    # configuration failures — log Kubo's stderr (``_run`` does) and return
    # non-zero so ``main`` exits cleanly instead of dying on a bare
    # CalledProcessError traceback.
    """
    if (repo / "config").exists():
        return None
    repo.mkdir(parents=True, exist_ok=True)
    try:
        _run([_ipfs_bin(), "init"], env={"IPFS_PATH": str(repo)})
    except subprocess.CalledProcessError:
        return 1
    return None


def _parse_multiaddrs(raw: str) -> list[str]:
    """Split a comma- or whitespace-separated multiaddr list."""
    return [part for part in re.split(r"[,\s]+", raw.strip()) if part]


def _valid_bootstrap_addrs(addrs: list[str]) -> list[str]:
    """Drop entries that cannot be multiaddrs.

    The old ``ipfs bootstrap add`` path rejected malformed peers at the CLI;
    writing ``Bootstrap`` directly removes that check, so keep a minimal
    guard — every real multiaddr begins with ``/`` (#4057).
    """
    valid = [a for a in addrs if a.startswith("/")]
    for bad in set(addrs) - set(valid):
        logger.warning("ignoring malformed bootstrap multiaddr %r", bad)
    return valid


def _set_island_config(
    repo: Path,
    api_port: int,
    gateway_port: int,
    swarm_port: int,
    announce: list[str] | None = None,
    bootstrap: list[str] | None = None,
) -> None:
    """Apply island-specific config directly to the Kubo config file.

    We edit the JSON config directly because `ipfs config --json` can fail
    or silently drop keys when the nested object does not exist.
    """
    config_file = repo / "config"
    if not config_file.exists():
        raise RuntimeError(f"Kubo config not found at {config_file}; repo may not be initialised")

    config: dict[str, Any] = json.loads(config_file.read_text())
    config.setdefault("Addresses", {})
    config["Addresses"]["API"] = f"/ip4/127.0.0.1/tcp/{api_port}"
    config["Addresses"]["Gateway"] = f"/ip4/127.0.0.1/tcp/{gateway_port}"
    config["Addresses"]["Swarm"] = [
        f"/ip4/0.0.0.0/tcp/{swarm_port}",
        f"/ip4/0.0.0.0/udp/{swarm_port}/quic-v1",
        f"/ip4/0.0.0.0/udp/{swarm_port}/quic-v1/webtransport",
    ]
    # A node behind a NAT or a container proxy only ever sees its private
    # address, so left empty it advertises something no outside peer can
    # dial. Set ISLAND_IPFS_ANNOUNCE to the address peers actually reach.
    config["Addresses"]["Announce"] = list(announce or [])
    config["AutoConf"] = {"Enabled": False}
    # AUDIT-IP-BOOTSTRAP-AUTO-BLOCKS-FRESH-REPO-1 (#4057): `ipfs init` leaves
    # Bootstrap: ["auto"], a placeholder only AutoConf can resolve. With
    # AutoConf off Kubo 0.43 exits "no usable bootstrap peers" — the wrapper
    # owns the list outright: configured peers, or [] on a fresh repo.
    config["Bootstrap"] = list(bootstrap or [])
    # #1951: with AutoConf off, Kubo's 'auto' placeholders in DNS/Routing/Ipns
    # are invalid and log ERROR on every start; pin concrete private-swarm
    # values instead. AutoTLS and delegated routing are public-network
    # features — both are incompatible with swarm.key pnet anyway.
    config["AutoTLS"] = {"Enabled": False}
    config["DNS"] = {"Resolvers": {}}
    routing = config.get("Routing") or {}
    routing["Type"] = "dht"
    routing["DelegatedRouters"] = []
    config["Routing"] = routing
    ipns = config.get("Ipns") or {}
    ipns["DelegatedPublishers"] = []
    config["Ipns"] = ipns
    config["Gateway"] = config.get("Gateway", {})
    config["Gateway"]["PublicGateways"] = {}
    # IPFS-DAEMON-1 (#1670): write-then-rename — a crash mid-write used to
    # leave a truncated config that the next start could not parse.
    tmp_file = config_file.with_name(f"{config_file.name}.tmp")
    tmp_file.write_text(json.dumps(config, indent=2))
    os.replace(tmp_file, config_file)


def _swarm_key_fingerprint(key: str) -> str:
    """Short sha256 fingerprint of a swarm key — identifies it in logs
    without exposing the secret (#4058)."""
    import hashlib

    return hashlib.sha256(key.strip().encode()).hexdigest()[:16]


def _generate_swarm_key() -> str:
    import secrets

    return f"/key/swarm/psk/1.0.0/\n/base16/\n{secrets.token_hex(32)}\n"


# AUDIT-IP-ENV-KEY-OVERWRITES-VALID-KEY-1 (#4059): ISLAND_SWARM_KEY used to be
# written over swarm.key on every start with O_TRUNC and no format check — a
# key pasted on one line destroyed the valid key, no copy kept, and Kubo then
# exited "failed to configure private network: EOF". The env value must be
# the three-line swarm-key document, an existing different key is only
# replaced with an explicit rotate flag, and the write is temp+rename.
_SWARM_KEY_RE = re.compile(r"^/key/swarm/psk/1\.0\.0/\n/base16/\n[0-9a-fA-F]{64}$")


def _validate_swarm_key(key: str) -> str:
    """Return the normalized key document or raise on a malformed paste."""
    normalized = key.strip()
    if not _SWARM_KEY_RE.match(normalized):
        raise RuntimeError(
            "ISLAND_SWARM_KEY is not a valid swarm key: expected the three-line "
            "'/key/swarm/psk/1.0.0/\\n/base16/\\n<64 hex>' document"
        )
    return normalized + "\n"


def _write_swarm_key(
    repo: Path,
    key: str | None,
    allow_generate: bool = False,
    allow_rotate: bool = False,
) -> None:
    key_file = repo / "swarm.key"

    # The swarm key is a secret: create 0o600 — write_text-then-chmod leaves
    # a umask-permission window. Write-then-rename so a crash mid-write never
    # leaves a truncated key (#4059).
    def _write_secret(text: str) -> None:
        tmp_file = key_file.with_name(f"{key_file.name}.tmp")
        fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp_file, key_file)

    if key is not None:
        key = _validate_swarm_key(key)
        if key_file.exists() and key_file.read_text().strip() != key.strip() and not allow_rotate:
            raise RuntimeError(
                f"Refusing to replace existing swarm key for island IPFS repo {repo} "
                "with a different ISLAND_SWARM_KEY; set ISLAND_SWARM_KEY_ROTATE=1 to rotate deliberately"
            )
        _write_secret(key)
    elif not key_file.exists():
        if allow_generate:
            generated = _generate_swarm_key()
            _write_secret(generated)
            # AUDIT-IP-HUB-DEFAULT-MINTS-SWARM-KEY-SILENTLY-1 (#4058): minting
            # a swarm key is a one-shot identity decision — the coordinator
            # serves whatever is on disk, so say loudly what was minted.
            # The fingerprint identifies the key without printing it.
            logger.warning(
                "generated a new island swarm key for repo %s (fingerprint sha256:%s…); "
                "peers need this exact key via the coordinator",
                repo,
                _swarm_key_fingerprint(generated),
            )
        else:
            raise RuntimeError(
                f"Missing swarm key for island IPFS repo {repo}. Set ISLAND_SWARM_KEY or place swarm.key in the repo."
            )


def _preflight_swarm_key(repo: Path, args: argparse.Namespace) -> tuple[str | None, int | None]:
    """Resolve + validate the swarm key and check presence BEFORE ``ipfs init``.

    AUDIT-IP-HUB-DEFAULT-MINTS-SWARM-KEY-SILENTLY-1 (#4058): a missing key on
    a non-hub node is a provisioning error — exit loudly here, not mint
    silently (hub) or traceback after the repo exists. Returns
    ``(normalized_key, None)`` on success or ``(None, exit_code)``.
    """
    swarm_key = args.swarm_key or None
    if swarm_key is not None:
        try:
            return _validate_swarm_key(swarm_key), None
        except RuntimeError as e:
            logger.error("%s", e)
            return None, 2
    if not args.hub and not (repo / "swarm.key").exists():
        logger.error(
            "missing swarm key for island repo %s — set ISLAND_SWARM_KEY, place swarm.key in the repo, "
            "or set ISLAND_IPFS_HUB=true on the hub to mint one explicitly",
            repo,
        )
        return None, 1
    return swarm_key, None


def _prepare_repo(args: argparse.Namespace) -> tuple[Path | None, int | None]:
    """Resolve the repo path and bring it to daemon-ready state.

    AUDIT-IP-HUB-DEFAULT-MINTS-SWARM-KEY-SILENTLY-1 (#4058): the swarm-key
    story is resolved BEFORE ``ipfs init`` creates a repo — a missing key on
    a non-hub node is a provisioning error and exits loudly here, not minted
    silently (hub) or traceback later. Returns ``(repo, None)`` on success.
    """
    try:
        repo = _resolve_repo_arg(args.repo, args.island_id) if args.repo else _repo_path(args.island_id)
    except ValueError as e:
        logger.error("%s", e)
        return None, 2

    swarm_key, early_rc = _preflight_swarm_key(repo, args)
    if early_rc is not None:
        return None, early_rc

    init_rc = _init_repo(repo)
    if init_rc is not None:
        return None, init_rc
    try:
        _write_swarm_key(
            repo,
            swarm_key,
            allow_generate=args.hub,
            allow_rotate=args.swarm_key_rotate,
        )
    except RuntimeError as e:
        logger.error("%s", e)
        return None, 1
    bootstrap = _valid_bootstrap_addrs(_parse_multiaddrs(args.bootstrap))
    _set_island_config(
        repo,
        args.api_port,
        args.gateway_port,
        args.swarm_port,
        _parse_multiaddrs(args.announce),
        bootstrap,
    )
    return repo, None


def main(argv: list[str] | None = None) -> int:
    argv = list(argv or sys.argv[1:])
    parser = argparse.ArgumentParser(description="Run a private island IPFS daemon")
    parser.add_argument("--island-id", default=os.environ.get("ISLAND_ID", ""), help="Island identifier")
    parser.add_argument("--repo", default=os.environ.get("ISLAND_IPFS_REPO", ""), help="IPFS repository path")
    parser.add_argument("--api-port", type=int, default=int(os.environ.get("ISLAND_IPFS_API_PORT", "5002")))
    parser.add_argument("--gateway-port", type=int, default=int(os.environ.get("ISLAND_IPFS_GATEWAY_PORT", "8081")))
    parser.add_argument("--swarm-port", type=int, default=int(os.environ.get("ISLAND_IPFS_SWARM_PORT", "4002")))
    parser.add_argument(
        "--bootstrap",
        default=os.environ.get("ISLAND_IPFS_BOOTSTRAP", ""),
        help="Hub multiaddr(s) to bootstrap, comma-separated",
    )
    parser.add_argument(
        "--announce",
        default=os.environ.get("ISLAND_IPFS_ANNOUNCE", ""),
        help="Multiaddr(s) peers should dial to reach this node, comma-separated",
    )
    parser.add_argument("--swarm-key", default=os.environ.get("ISLAND_SWARM_KEY", ""), help="Swarm key contents")
    parser.add_argument(
        "--swarm-key-rotate",
        action="store_true",
        default=os.environ.get("ISLAND_SWARM_KEY_ROTATE", "").lower() in ("1", "true", "yes"),
        help="Allow ISLAND_SWARM_KEY to replace a different existing swarm.key (#4059)",
    )
    parser.add_argument(
        "--hub", action="store_true", default=os.environ.get("ISLAND_IPFS_HUB", "").lower() in ("1", "true", "yes")
    )
    args = parser.parse_args(argv)

    if not args.island_id:
        logger.error("--island-id or ISLAND_ID is required")
        return 1
    try:
        _validate_island_id(args.island_id)
    except ValueError as e:
        logger.error("%s", e)
        return 2
    for name, port in (
        ("--api-port", args.api_port),
        ("--gateway-port", args.gateway_port),
        ("--swarm-port", args.swarm_port),
    ):
        if not 1 <= port <= 65535:
            logger.error("%s must be in 1-65535, got %s", name, port)
            return 2

    repo, early_rc = _prepare_repo(args)
    if early_rc is not None or repo is None:
        return early_rc or 1

    cmd = [_ipfs_bin(), "daemon", "--enable-gc"]
    # #4066: GOLOG_* tunes Kubo's own logging — an operator raising the
    # island daemon's level from its env file must actually reach Kubo.
    env = subprocess_env(include_prefixes=("IPFS_", "GOLOG_"))
    env["IPFS_PATH"] = str(repo)
    env["IPFS_FORCE_PNET"] = "1"
    # #1951: ShareTCPListener is unsupported under pnet; TCP mux off removes
    # the libp2p ERROR line (small private swarm — extra sockets are fine).
    env["LIBP2P_TCP_MUX"] = "false"

    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=1,
        universal_newlines=True,
        # #4065: strict UTF-8 made one undecodable byte raise inside the
        # forwarding loop — the exception stayed pending through
        # `finally: proc.wait()` while the child kept writing into an
        # unread pipe until it blocked. Replacement chars cost one line,
        # never the log stream or the daemon.
        errors="replace",
    )

    def _forward(signum: int, _frame: object) -> None:
        try:
            proc.send_signal(signum)
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, _forward)
    signal.signal(signal.SIGINT, _forward)

    # #4065: the forwarding loop and its failure handling live in
    # kubo_log.forward_child_output — one copy, so the terminate-before-wait
    # fix cannot drift between the two wrappers again.
    return forward_child_output(proc)


if __name__ == "__main__":
    sys.exit(main())
