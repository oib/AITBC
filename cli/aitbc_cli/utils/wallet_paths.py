"""Resolve the CLI file-wallet directory.

Service wallets on a node live under ``/var/lib/aitbc/wallets``.  The default
for a normal user is still ``~/.aitbc/wallets``.  The service users
(``aitbc`` and ``aitbc-wallet``) resolve to ``/var/lib/aitbc/wallets`` even when
their interactive ``$HOME`` is ``/home/aitbc`` or similar, so services and
operator shells share one standard.
"""

from __future__ import annotations

import json
import os
import pwd
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

# Service directories searched in addition to the configured wallet_dir.
# The old ``/var/lib/aitbc/.aitbc/wallets`` path is no longer supported.
_SERVICE_WALLET_DIRS = ["/var/lib/aitbc/wallets"]


def _default_wallet_dir() -> Path:
    """Return the default wallet directory for the current user.

    * ``AITBC_WALLET_DIR`` always wins.
    * The ``aitbc`` and ``aitbc-wallet`` system accounts always use
      ``/var/lib/aitbc/wallets``.
    * Any other account keeps the original ``~/.aitbc/wallets`` default.
    """
    home = Path.home()
    if home == Path("/var/lib/aitbc"):
        return home / "wallets"
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        user = ""
    if user in ("aitbc", "aitbc-wallet"):
        return Path("/var/lib/aitbc/wallets")
    return home / ".aitbc" / "wallets"


def wallet_dir(override: Path | str | None = None) -> Path:
    """Return the directory that holds ``<name>.json`` file wallets.

    Precedence: explicit *override*, then ``AITBC_WALLET_DIR``, then the
    default home-based wallet directory.
    """
    if override is not None:
        return Path(override)
    env = os.getenv("AITBC_WALLET_DIR")
    if env:
        return Path(env)
    return _default_wallet_dir()


def wallet_search_dirs() -> list[Path]:
    """Return all directories that should be searched for file wallets.

    For load/sign/read paths only: commands that remove, overwrite, re-key
    or export a wallet file — or that write the wallet file back after
    loading it (``wallet delete``/``restore``/``import``/``backup``/
    ``export`` and the ``earn``/``spend``/``liquidity_stake``/
    ``liquidity_unstake`` bookkeeping re-saves) — must keep resolving in the
    configured ``wallet_dir`` alone: a service-managed wallet file must
    never receive a CLI write (CLI-6 + CLI-6c ASK answers). Send/sign
    commands use this shared order.
    """
    dirs: list[Path] = [wallet_dir()]
    seen = {dirs[0]}
    for candidate in _SERVICE_WALLET_DIRS:
        p = Path(candidate)
        if p not in seen:
            seen.add(p)
            dirs.append(p)
    return dirs


@dataclass
class WalletSearchResult:
    """Outcome of resolving a wallet name across the search directories.

    ``path`` is the winning file (first hit in search order); ``matches``
    lists every directory that also carries a ``<name>.json`` so callers can
    surface ambiguity instead of silently picking one. ``searched`` records
    every directory that was considered and ``unreadable`` those the caller
    cannot read — a service dir that exists but is root-only shows up in the
    error text instead of masquerading as a missing wallet.
    """

    name: str
    path: Path | None
    matches: list[Path] = field(default_factory=list)
    searched: list[Path] = field(default_factory=list)
    unreadable: list[Path] = field(default_factory=list)


def _dir_readable(directory: Path) -> bool:
    return directory.is_dir() and os.access(directory, os.R_OK | os.X_OK)


def find_wallet_file_report(wallet_name: str) -> WalletSearchResult:
    """Resolve ``<wallet_name>.json`` across the search directories with diagnostics."""
    searched: list[Path] = []
    unreadable: list[Path] = []
    matches: list[Path] = []
    for directory in wallet_search_dirs():
        searched.append(directory)
        candidate = directory / f"{wallet_name}.json"
        try:
            exists = candidate.exists()
        except OSError:
            exists = False
        if exists:
            if os.access(candidate, os.R_OK):
                matches.append(candidate)
            else:
                unreadable.append(candidate)
        elif directory.exists() and not _dir_readable(directory):
            unreadable.append(directory)
    return WalletSearchResult(
        name=wallet_name,
        path=matches[0] if matches else None,
        matches=matches,
        searched=searched,
        unreadable=unreadable,
    )


def find_wallet_file(wallet_name: str) -> Path | None:
    """Find a file wallet by name across the configured and service directories."""
    return find_wallet_file_report(wallet_name).path


# --- Env-scoped active wallet (#2729) ---------------------------------------
#
# ``wallet switch`` used to write ``active_wallet`` into the global
# ``~/.aitbc/config.yaml`` even when the wallet only resolved through an
# ``AITBC_WALLET_DIR`` override — leaking a scratch-dir-only name into
# global config and breaking every later unscoped invocation. When the
# override is active the active-wallet pointer lives in
# ``<AITBC_WALLET_DIR>/.active_wallet`` instead, and the global config is
# neither read nor written.


def env_wallet_dir_override_active() -> bool:
    """True when ``AITBC_WALLET_DIR`` is set (wallet resolution is scoped)."""
    return bool(os.getenv("AITBC_WALLET_DIR"))


def scoped_active_wallet_path() -> Path | None:
    """Path of the env-scoped active-wallet pointer, or None when unscoped."""
    env = os.getenv("AITBC_WALLET_DIR")
    return Path(env) / ".active_wallet" if env else None


def read_scoped_active_wallet() -> str | None:
    """Active wallet name recorded under the ``AITBC_WALLET_DIR`` scope."""
    path = scoped_active_wallet_path()
    if path is None:
        return None
    try:
        name = path.read_text().strip()
    except OSError:
        return None
    return name or None


def write_scoped_active_wallet(name: str | None) -> None:
    """Record (or clear, with None) the env-scoped active wallet."""
    path = scoped_active_wallet_path()
    if path is None:
        return
    if name is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(name + "\n")


def is_service_wallet_path(path: Path) -> bool:
    """True when *path* sits inside one of the service wallet directories."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    for candidate in _SERVICE_WALLET_DIRS:
        try:
            base = Path(candidate).resolve()
        except OSError:
            base = Path(candidate).absolute()
        if resolved == base or base in resolved.parents:
            return True
    return False


def service_dir_wallet_note(report: WalletSearchResult, *, explicit: bool = False) -> str | None:
    """``Using wallet file: <path>`` when a name search resolved into a service
    wallet directory — the location an operator least expects a bare name to
    land. ``explicit`` suppresses the note for callers that passed an explicit
    path (``--wallet-path``/``--private-key-file``/``keystore_dir``), per the
    CLI-6 ASK answer: only the path is printed, never file contents.
    """
    if explicit or report.path is None or not is_service_wallet_path(report.path):
        return None
    return f"Using wallet file: {report.path}"


def wallet_not_found_hint(report: WalletSearchResult) -> str:
    """Render the searched-directory block for a failed name resolution.

    Names every directory looked at and marks the ones this caller cannot
    read, so a root-only service dir is distinguishable from a missing wallet.
    Paths only — never file contents.
    """
    parts = []
    for directory in report.searched:
        if directory in report.unreadable:
            parts.append(f"{directory} (unreadable)")
        elif not directory.exists():
            parts.append(f"{directory} (missing)")
        else:
            parts.append(str(directory))
    return "searched: " + ", ".join(parts)


def ambiguous_wallet_note(report: WalletSearchResult) -> str | None:
    """Note to print when the name resolves in more than one directory.

    The first hit in search order wins; the note names the path actually
    used so the choice is visible instead of implicit.
    """
    if len(report.matches) < 2 or report.path is None:
        return None
    others = ", ".join(str(p) for p in report.matches if p != report.path)
    return f"wallet '{report.name}' found in multiple directories; using {report.path} (also present at: {others})"


def wallet_not_found_message(report: WalletSearchResult) -> str:
    """Full operator-facing text for a failed wallet-name resolution."""
    daemon = daemon_keystore_has(report.name)
    lines = [f"Wallet '{report.name}' not found as a file wallet."]
    lines.append("  " + wallet_not_found_hint(report))
    if report.unreadable:
        lines.append("  unreadable: " + ", ".join(str(p) for p in report.unreadable))
    if daemon is True:
        lines.append(
            "  the name exists in the wallet daemon keystore — signing needs a file wallet; pass --wallet-path <file>"
        )
    else:
        lines.append("  pass --wallet-path <file> to point at it directly")
    return "\n".join(lines)


def wallet_write_restricted_message(report: WalletSearchResult) -> str:
    """Not-found text for commands that write the wallet file after loading.

    These commands resolve names in the configured wallet dir only (CLI-6c
    ASK answer), so the message still reports the full shared search — a
    name that exists only in the service dir is named, along with the
    restriction that keeps CLI bookkeeping off service-managed files.
    """
    lines = [f"Wallet '{report.name}' not found in the configured wallet directory."]
    lines.append("  " + wallet_not_found_hint(report))
    if report.path is not None and is_service_wallet_path(report.path):
        lines.append(
            f"  found at {report.path} — this command writes the wallet file, so it resolves "
            "names in the configured wallet directory only; pass --wallet-path to use that file explicitly"
        )
    elif report.unreadable:
        lines.append("  unreadable: " + ", ".join(str(p) for p in report.unreadable))
    if report.path is None:
        daemon = daemon_keystore_has(report.name)
        if daemon is True:
            lines.append("  the name exists in the wallet daemon keystore — pass --wallet-path <file>")
        else:
            lines.append("  pass --wallet-path <file> to point at it directly")
    return "\n".join(lines)


def daemon_keystore_has(wallet_name: str) -> bool | None:
    """True/False when the wallet daemon answers whether it knows the name.

    ``None`` means the daemon could not be asked (unreachable, no config),
    so callers only claim daemon membership on a definite answer. Read-only
    probe with a short timeout — used to explain "wallet list shows it but
    send cannot sign" cases.
    """
    try:
        from ..config import _resolve_wallet_api_key, get_config
        from .http_client import AITBCHTTPClient

        config = get_config()
        base_url = getattr(config, "wallet_url", "") or ""
        if not base_url:
            return None
        client = AITBCHTTPClient(
            base_url=base_url.rstrip("/"),
            timeout=2,
            max_retries=0,
            api_key=_resolve_wallet_api_key(config),
        )
        data = client.get("/v1/wallets")
        items = (data.get("wallets") or data.get("items") or []) if isinstance(data, dict) else []
        for item in items:
            if wallet_name in (item.get("wallet_id"), item.get("wallet_name")):
                return True
        return False
    # list probe — unreadable wallet index means no match
    except Exception:  # noqa: BLE001
        return None


def multisig_recipient_refusal(to_address: str, dirs: Iterable[Path]) -> str | None:
    """Refusal message when ``to_address`` is a recorded multisig address.

    Multisig records (``<name>_multisig.json``) are local proposal ledgers
    with no spendable key — the address can receive funds but nothing can
    ever sign a spend from it (#2362). Every send path must consult this
    guard; #2499 moved it here so ``transactions send``/batch/MCP and any
    future ``--to``/``--recipient`` command share one check across all
    wallet search dirs. Returns ``None`` when the address is not a recorded
    multisig.
    """
    target = to_address.lower()
    for directory in dirs:
        try:
            paths = list(Path(directory).glob("*_multisig.json"))
        except OSError:
            continue
        for path in paths:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            address = data.get("address")
            if isinstance(address, str) and address.lower() == target:
                name = path.name[: -len("_multisig.json")]
                return (
                    f"{to_address} is the address of multisig wallet '{name}' — it has no "
                    "spendable key, so funds sent there are unrecoverable. Settle through an "
                    "escrow flow or send from an authorized signer instead."
                )
    return None
