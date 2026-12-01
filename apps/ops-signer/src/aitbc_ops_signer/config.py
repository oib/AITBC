"""Service configuration.

Every value is operator-owned. Defaults below match the SEC-1 paper's
rollout decisions (1 AIT per tx / 5 AIT per day in chain units where
1 AIT = 36,000,000 units); the real values live in the root-owned env
file /etc/aitbc/ops-signer.env, read by the unit. Nothing here is a
secret -- the only secret is the wallet password, delivered exclusively
through the systemd credential ops-wallet-pass.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

ENABLED_FLAG = "AITBC_OPS_SIGNER_ENABLED"
CREDENTIAL_NAME = "ops-wallet-pass"

DEFAULT_MAX_PER_TX = 36_000_000  # 1 AIT
DEFAULT_MAX_PER_DAY = 180_000_000  # 5 AIT
DEFAULT_FEE_UNITS = 3_600  # 0.0001 AIT -- the fee the CLI charges on a 0.01 send


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


# Sanity ceiling for the spend caps (#3494): 100 AIT in chain units —
# two orders of magnitude above the 5 AIT/day default. A cap above this
# is a units/typo error, not policy; refusing to start surfaces it
# instead of silently running a bound the operator did not mean.
MAX_SANE_CAP_UNITS = 3_600_000_000


def _env_cap(name: str, default: int) -> int:
    """Spend-cap env parse that fails loudly (#3494).

    ``_env_int``'s silent default turns `OPS_MAX_PER_DAY=36,000,000`
    (the README's own formatting) or a zero/negative value into either
    the loose 5 AIT/day default or a disabled bound — the operator
    believes a tighter limit is running. An unreadable, non-positive,
    or absurd cap refuses startup and names the variable.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not an integer cap — fix or unset it; refusing to start") from None
    if value <= 0:
        raise ValueError(f"{name}={value} must be positive — a zero/negative cap disables the bound it enforces")
    if value > MAX_SANE_CAP_UNITS:
        raise ValueError(
            f"{name}={value} exceeds the sane ceiling {MAX_SANE_CAP_UNITS} units (100 AIT) — check for a units typo"
        )
    return value


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def enabled() -> bool:
    """The service does nothing unless the flag is explicitly true."""
    return os.getenv(ENABLED_FLAG, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    socket_path: str = "/run/aitbc-ops-signer.sock"
    socket_mode: int = 0o660
    peer_group: str = "aitbc-ops"
    allow_file: str = "/etc/aitbc/ops-signer.allow"
    max_per_tx: int = DEFAULT_MAX_PER_TX
    max_per_day: int = DEFAULT_MAX_PER_DAY
    fee_units: int = DEFAULT_FEE_UNITS
    # #3496: root-only state dir (the unit's StateDirectory=aitbc-ops-signer,
    # mode 0700). The cap ledger and audit trail must not live under
    # /var/lib/aitbc — unprivileged AITBC services own that tree and can
    # rename or rewrite entries in it, which would reset the cap, erase
    # the #2827/#3491 dedupe rows, and remove the audit record. This is
    # outside #3498's /var/lib/aitbc/ops-signer dir for exactly that
    # reason: a subdirectory of an aitbc-writable parent is still
    # swappable by the service user.
    ledger_path: str = "/var/lib/aitbc-ops-signer/ledger.db"
    audit_path: str = "/var/lib/aitbc-ops-signer/audit.log"
    wallet_path: str = "/var/lib/aitbc/wallets/ops.json"
    credential_file: str = "/etc/aitbc/credentials/ops-wallet-pass"
    rpc_url: str = "http://127.0.0.1:8202"
    chain_id: str = ""  # empty = resolved from the rpc /health at sign time
    max_request_bytes: int = 65_536
    # Per-connection socket deadline: a peer that stops sending must not
    # pin a handler thread forever (#3499).
    conn_timeout: float = 30.0
    # Bound on concurrent connection handlers. Excess connections get an
    # immediate {"result":"busy"} refusal instead of an unbounded thread
    # each (#3499).
    max_handlers: int = 16

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            socket_path=os.getenv("OPS_SIGNER_SOCK", cls.socket_path),
            peer_group=os.getenv("OPS_SIGNER_GROUP", cls.peer_group),
            allow_file=os.getenv("OPS_SIGNER_ALLOW_FILE", cls.allow_file),
            max_per_tx=_env_cap("OPS_MAX_PER_TX", cls.max_per_tx),
            max_per_day=_env_cap("OPS_MAX_PER_DAY", cls.max_per_day),
            fee_units=_env_int("OPS_FEE_UNITS", cls.fee_units),
            ledger_path=os.getenv("OPS_LEDGER_PATH", cls.ledger_path),
            audit_path=os.getenv("OPS_AUDIT_LOG", cls.audit_path),
            wallet_path=os.getenv("OPS_WALLET_PATH", cls.wallet_path),
            credential_file=os.getenv("OPS_CREDENTIAL_FILE", cls.credential_file),
            rpc_url=os.getenv("OPS_SIGNER_RPC_URL", cls.rpc_url),
            chain_id=os.getenv("OPS_CHAIN_ID", cls.chain_id),
            conn_timeout=_env_float("OPS_CONN_TIMEOUT", cls.conn_timeout),
            max_handlers=_env_int("OPS_SIGNER_MAX_HANDLERS", cls.max_handlers),
        )
