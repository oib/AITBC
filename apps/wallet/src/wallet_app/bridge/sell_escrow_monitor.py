"""
Escrowed AIT→ETH sell monitor (ETH-10 phase 1, Sepolia only).

Polls the AITBC chain for TRANSFERs sent to the dedicated ``AIT_SELL_ESCROW``
address carrying ``payload.sell_quote``. A matched quote lets the hub release
ETH from its own bridge wallet; the escrowed AIT then settles to the hub
treasury. Locks with no live quote, expired deadlines or failed releases are
refunded escrow → shop. The escrow key is hub custody infrastructure — it can
move only the AIT shops locked in, never a node wallet.

Fail closed: ``SELL_ESCROW_ENABLED`` defaults to false, and without
``AIT_SELL_ESCROW`` (address) + ``SELL_ESCROW_WALLET_PATH`` /
``SELL_ESCROW_CREDENTIAL_FILE`` (the escrow key slot, custodied like an
ops-signer entry: encrypted wallet JSON + sealed credential) +
``SELL_TREASURY_ADDRESS`` the monitor and quote routes stay disabled; nothing
falls back to the bridge payout key or the treasury key. Key material is read
from the slot at signing time only — never from an env value, never logged.
ETH release and outcome verification reuse the ETH-9/ETH-9b machinery in
``bridge_withdraw_monitor`` — there is no second "is the ETH out?" here.

Escrow sweeps (settle → treasury, refund → shop) are serialized: at most one
is in flight at a time, and a row leaves ``settling``/``refunding`` only when
its outflow is found *sealed* — matched on nonce + recipient + amount +
``payload.sell_ref`` — or resolved to ``needs_review_sweep``. Each sweep spends the
moved amount plus the standard 0.01 AIT fee; the escrow needs a small seed
AIT balance for those fees (see docs/ops/sell-escrow-runbook.md).
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import timedelta

from wallet_app.rpc_parse import require_account_view
from wallet_app.utc_time import parse_block_time, parse_stored, utc_now
from decimal import Decimal
from typing import Any, cast

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.utils import units_to_ait
from aitbc.utils.env import subprocess_env
from aitbc.crypto.signature_recovery import canonical_address

from . import bridge_withdraw_monitor as wdm
from .bridge_db import (
    escrow_inbox_backlog,
    get_escrow_inbox_pending,
    get_open_sell_locks,
    get_sell_lock_by_ait_tx_hash,
    mark_escrow_inbox_done,
    record_escrow_inbox_attempt,
    upsert_escrow_scan_inbox,
    get_sell_pending_eth_reserve,
    get_sell_quote,
    get_sell_quotes_by_status,
    init_db,
    insert_sell_lock,
    monitor_mark,
    purge_old_sell_quotes,
    update_sell_lock_status as update_sell_lock_status,
    update_sell_quote_status,
)

# Re-exported so tests' ``sellmon.get_eth_prices_fresh`` patches and the
# settlement module's deferred delegates keep resolving at call time.
from .price_api import get_eth_prices_fresh as get_eth_prices_fresh
from .sell_escrow_settlement import (
    AIT_ESCROW_SWEEP_LOCK as AIT_ESCROW_SWEEP_LOCK,
    _FEE_FLOAT_DEFICIT_MARK as _FEE_FLOAT_DEFICIT_MARK,
    _SELL_BINDING_STATUSES as _SELL_BINDING_STATUSES,
    _SELL_STATUS_HANDLERS as _SELL_STATUS_HANDLERS,
    _check_inbound_lock as _check_inbound_lock,
    _eth_for_lock_at_quote as _eth_for_lock_at_quote,
    _escrow_sweep as _escrow_sweep,
    _exchange_inflight_sweep as _exchange_inflight_sweep,
    _expected_sweep as _expected_sweep,
    _fee_float_warned as _fee_float_warned,
    _find_escrow_outflow as _find_escrow_outflow,
    _handle_inflight as _handle_inflight,
    _handle_locked as _handle_locked,
    _handle_orphaned as _handle_orphaned,
    _handle_released as _handle_released,
    _handle_stale_price as _handle_stale_price,
    _outflow_terminal_gate as _outflow_terminal_gate,
    _parked_refund_reason as _parked_refund_reason,
    _price_lock_eth_amount as _price_lock_eth_amount,
    _process_sell_lock as _process_sell_lock,
    _quote_admits_lock as _quote_admits_lock,
    _refund_lock as _refund_lock,
    _refund_pending_lock as _refund_pending_lock,
    _refund_queued_fee_lock as _refund_queued_fee_lock,
    _release_eth_for_lock as _release_eth_for_lock,
    _resolve_escrow_sweep as _resolve_escrow_sweep,
    _resolve_lock_release_failure as _resolve_lock_release_failure,
    _settle_lock as _settle_lock,
    _sign_escrow_transfer as _sign_escrow_transfer,
    _sweep_fee_ait as _sweep_fee_ait,
    _sweep_rebroadcasts_exhausted as _sweep_rebroadcasts_exhausted,
    _update_lock_status_with_retry as _update_lock_status_with_retry,
    _verify_sell_release_outcome as _verify_sell_release_outcome,
    compute_sell_quote as compute_sell_quote,
)

logger = get_logger(__name__)

_db_initialized = False
_sell_polling_enabled: bool = True

# #3350: loop liveness for the status document and the quote gate.
# ``alive`` is tri-state: None = the loop has never run in this process
# (tests, CLI probes — liveness unknown, not proven dead), True = inside
# sell_monitor_loop, False = the loop ran and exited. ``last_poll_at`` is
# the last completed poll_sells_once attempt.
_sell_monitor_state: dict[str, Any] = {"alive": None, "last_poll_at": None}

# Startup-validation retry: a transient key-slot failure (credential
# runtime dir not ready, decrypt timeout) must not end the lane — the loop
# retries with exponential backoff capped at the poll interval's scale.
_SELL_STARTUP_RETRY_INITIAL_SECONDS = 5.0
_SELL_STARTUP_RETRY_MAX_SECONDS = 300.0


def sell_monitor_liveness() -> dict[str, Any]:
    """Monitor-loop liveness for status surfaces — see ``_sell_monitor_state``."""
    return dict(_sell_monitor_state)


# A row in one of these statuses holds a persisted sweep intent (escrow
# nonce + signed blob). Sweep serialization: at most one may exist; a new
# sweep waits until it is sealed or resolved.
_INFLIGHT_SWEEP_STATUSES = ("settling", "refunding")


@dataclass(frozen=True)
class SellConfig:
    """Validated sell-escrow configuration. Carries only the key *slot*
    locations (wallet JSON + sealed credential paths) — key material is
    loaded inside the signing call frame and never stored here."""

    escrow_address: str
    escrow_wallet_path: str
    escrow_credential_file: str
    escrow_credential_name: str
    treasury_address: str
    chain_id: str
    max_eth_per_tx: Decimal
    max_eth_per_day: Decimal
    min_reserve_eth: Decimal
    max_payout_fraction: Decimal
    release_deadline_seconds: int
    orphan_blocks: int
    sell_seal_depth: int
    quote_expiry_seconds: int
    quote_retention_seconds: int
    poll_interval: int


def _decimal_env(env: str, default: str) -> Decimal:
    raw = os.getenv(env, default)
    try:
        value = Decimal(raw)
    except (ArithmeticError, TypeError, ValueError) as e:
        raise ValueError(f"{env}={raw!r} is not a number") from e
    # #2895: Decimal("Infinity")/"-Infinity" pass the <= 0 check (and NaN
    # would raise InvalidOperation on it) — a non-finite cap silently
    # disables every bound built on it. Reject before comparing.
    if not value.is_finite():
        raise ValueError(f"{env}={raw!r} must be finite")
    if value <= 0:
        raise ValueError(f"{env}={raw!r} must be positive")
    return value


def _positive_int_env(env: str, default: str) -> int:
    raw = os.getenv(env, default)
    try:
        value = int(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{env}={raw!r} is not an integer") from e
    if value <= 0:
        raise ValueError(f"{env}={raw!r} must be positive")
    return value


def _payout_fraction_env() -> Decimal:
    """``BRIDGE_MAX_PAYOUT_FRACTION`` is a fraction: ``0 < f <= 1`` (#3357).

    ``_decimal_env`` already refuses non-finite/non-positive; a value above
    # 1 would size releases off more than the whole float.
    """
    value = _decimal_env("BRIDGE_MAX_PAYOUT_FRACTION", "0.5")
    if value > 1:
        raise ValueError(f"BRIDGE_MAX_PAYOUT_FRACTION={value} must be <= 1")
    return value


def _sell_config() -> SellConfig:
    """Parse and validate sell-escrow env config.

    Missing cap/reserve/deadline keys use the documented defaults; an invalid
    value raises ValueError so the monitor refuses to start while the
    withdraw monitor keeps running. Missing escrow/signer/treasury raises —
    there is no fallback key.
    """
    escrow_address = os.getenv("AIT_SELL_ESCROW", "")
    wallet_path = os.getenv("SELL_ESCROW_WALLET_PATH", "/var/lib/aitbc/wallets/ait-sell-escrow.json")
    credential_file = os.getenv("SELL_ESCROW_CREDENTIAL_FILE", "/etc/aitbc/credentials/sell-escrow-pass")
    credential_name = os.getenv("SELL_ESCROW_CREDENTIAL_NAME", "sell-escrow-pass")
    treasury = os.getenv("SELL_TREASURY_ADDRESS", "")
    if not escrow_address:
        raise ValueError("AIT_SELL_ESCROW (escrow address) not configured")
    if not wallet_path:
        raise ValueError("SELL_ESCROW_WALLET_PATH (escrow key slot) not configured")
    if not credential_file:
        raise ValueError("SELL_ESCROW_CREDENTIAL_FILE (escrow key slot) not configured")
    if not treasury:
        raise ValueError("SELL_TREASURY_ADDRESS (settle target) not configured")
    # No default: signing a sweep on the wrong chain id is how replayed or
    # rejected transactions happen. Missing env = refuse to sign.
    chain_id = os.getenv("CHAIN_ID", "")
    if not chain_id:
        raise ValueError("CHAIN_ID not configured — refusing to sign escrow sweeps")

    escrow_addr = canonical_address(escrow_address)
    treasury_addr = canonical_address(treasury)
    # #3357: treasury == escrow turns every orphan refund into an
    # escrow→escrow sweep that locks again and refunds again — an endless
    # loop burning the 0.01 AIT sweep fee each cycle.
    if escrow_addr.lower() == treasury_addr.lower():
        raise ValueError("SELL_TREASURY_ADDRESS must differ from AIT_SELL_ESCROW — escrow→escrow refunds loop forever")

    max_eth_per_tx = _decimal_env("SELL_MAX_ETH_PER_TX", "0.01")
    max_eth_per_day = _decimal_env("SELL_MAX_ETH_PER_DAY", "0.03")
    min_reserve_eth = _decimal_env("ETH_WITHDRAW_MIN_RESERVE", "0.005")
    max_payout_fraction = _payout_fraction_env()
    release_deadline_seconds = _positive_int_env("SELL_RELEASE_DEADLINE", "3600")
    orphan_blocks = _positive_int_env("SELL_LOCK_ORPHAN_BLOCKS", "150")
    # #1269: AIT-side seal depth a sell lock must reach before the monitor
    # spends anything on it (ETH release or AIT refund). Same convention as
    # bridge_withdraw_monitor.WITHDRAW_SEAL_DEPTH: defaults to the
    # deposit-side BRIDGE_CONFIRMATIONS (3); a tip-height lock can still
    # reorg out, which would leave ETH released against un-sealed AIT.
    # #2895: route through _positive_int_env — a raw int() accepted
    # SELL_SEAL_DEPTH=0/-1, silently disabling the reorg gate.
    sell_seal_depth = _positive_int_env("SELL_SEAL_DEPTH", os.getenv("BRIDGE_CONFIRMATIONS", "3"))
    # #3357: an orphan window shorter than the seal depth refunds locks
    # before the depth gate has had its say.
    if orphan_blocks < sell_seal_depth:
        raise ValueError(
            f"SELL_LOCK_ORPHAN_BLOCKS ({orphan_blocks}) must be >= the sell seal depth ({sell_seal_depth}) — "
            "a shorter orphan window refunds before the depth gate"
        )
    quote_expiry_seconds = _positive_int_env("SELL_QUOTE_EXPIRY_SECONDS", "900")
    # #3363: dead quotes ('expired'/'locked', unreferenced by an open
    # lock) are purged past this age — the table was never pruned, so
    # every per-shop quote request and poll full-scanned history.
    quote_retention_seconds = _positive_int_env("SELL_QUOTE_RETENTION_SECONDS", "604800")
    poll_interval = _positive_int_env("SELL_POLL_INTERVAL", "30")

    return SellConfig(
        escrow_address=escrow_addr,
        escrow_wallet_path=wallet_path,
        escrow_credential_file=credential_file,
        escrow_credential_name=credential_name,
        treasury_address=treasury_addr,
        chain_id=chain_id,
        max_eth_per_tx=max_eth_per_tx,
        max_eth_per_day=max_eth_per_day,
        min_reserve_eth=min_reserve_eth,
        max_payout_fraction=max_payout_fraction,
        release_deadline_seconds=release_deadline_seconds,
        orphan_blocks=orphan_blocks,
        sell_seal_depth=sell_seal_depth,
        quote_expiry_seconds=quote_expiry_seconds,
        quote_retention_seconds=quote_retention_seconds,
        poll_interval=poll_interval,
    )


def sell_feature_enabled() -> bool:
    """Master switch: BRIDGE_ENABLED + SELL_ESCROW_ENABLED (default off)."""
    return wdm.BRIDGE_ENABLED and os.getenv("SELL_ESCROW_ENABLED", "false").lower() == "true"


def sell_config_status() -> tuple[bool, str]:
    """(enabled, reason) — the fail-closed gate routes and the monitor share."""
    if os.getenv("SELL_ESCROW_ENABLED", "false").lower() != "true":
        return (False, "sell escrow disabled")
    if not wdm.BRIDGE_ENABLED:
        return (False, "bridge disabled")
    try:
        _sell_config()
    except ValueError as e:
        return (False, str(e))
    if not wdm.release_lane_role_allows():
        return (False, "BLOCKCHAIN_MODE is not 'hub' — release lanes are hub-only (#3336)")
    return (True, "")


def sell_status_document() -> dict[str, Any]:
    """Non-secret sell-lane status document (CLI-5).

    One shape for the admin route and the sell_admin status verb: the
    fail-closed (enabled, reason) pair, the feature flags, and the parsed
    config minus every secret-bearing field — key-slot paths and credential
    names appear only as configured booleans, never their contents.
    """
    enabled, reason = sell_config_status()
    doc: dict[str, Any] = {
        "enabled": enabled,
        "reason": reason,
        "auto_poll": is_sell_polling_enabled(),
        "feature_enabled": sell_feature_enabled(),
        "flags": {
            "bridge_enabled": bool(wdm.BRIDGE_ENABLED),
            "sell_escrow_enabled": os.getenv("SELL_ESCROW_ENABLED", "false").lower() == "true",
        },
        "monitor": sell_monitor_liveness(),
        "config": None,
    }
    try:
        cfg = _sell_config()
    except ValueError:
        return doc
    doc["config"] = {
        "chain_id": cfg.chain_id,
        "escrow_address": cfg.escrow_address,
        "treasury_address": cfg.treasury_address,
        "max_eth_per_tx": str(cfg.max_eth_per_tx),
        "max_eth_per_day": str(cfg.max_eth_per_day),
        "min_reserve_eth": str(cfg.min_reserve_eth),
        "max_payout_fraction": str(cfg.max_payout_fraction),
        "release_deadline_seconds": cfg.release_deadline_seconds,
        "orphan_blocks": cfg.orphan_blocks,
        "quote_expiry_seconds": cfg.quote_expiry_seconds,
        "quote_retention_seconds": cfg.quote_retention_seconds,
        "poll_interval": cfg.poll_interval,
        "escrow_wallet_configured": bool(cfg.escrow_wallet_path),
        "escrow_credential_configured": bool(cfg.escrow_credential_file and cfg.escrow_credential_name),
    }
    return doc


# ---------------------------------------------------------------------------
# Escrow key slot — the ops-signer custody mechanism
#
# The escrow key lives in an encrypted wallet JSON file (same format the CLI
# and ops-signer read), with the wallet password sealed by systemd-creds and
# reached either through $CREDENTIALS_DIRECTORY/<name> (systemd
# LoadCredentialEncrypted) or `systemd-creds decrypt` on the credential file
# (LXC hosts, where credential mounts yield nothing — the ops-signer
# fallback). No key material or password ever appears in env values, argv,
# logs or this process's config.
# ---------------------------------------------------------------------------


class _CredentialMissing(Exception):
    """The escrow credential is absent/unreadable — refuse to sign."""


def _check_credential_file(path: Any) -> None:
    import stat
    from pathlib import Path

    path = Path(path)
    if not path.is_absolute():
        raise _CredentialMissing("escrow credential path not absolute")
    try:
        st = path.stat()
    except OSError:
        raise _CredentialMissing("escrow credential file missing or unreadable") from None
    # The sealed credential must be 0600 and owned by root or the service
    # account itself (aitbc-wallet runs as User=aitbc — unlike the root-owned
    # ops-signer). Anything world-readable or group-writable refuses.
    if st.st_uid not in (0, os.geteuid()):
        raise _CredentialMissing("escrow credential file not owned by root or the service user")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise _CredentialMissing("escrow credential file mode not 0600")


def _credential_from_dir(cfg: SellConfig) -> str | None:
    """The systemd credential dir copy of the wallet password, if mounted."""
    from pathlib import Path

    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        return None
    path = Path(cred_dir) / cfg.escrow_credential_name
    try:
        password = path.read_text().rstrip("\n")
    except OSError:
        return None
    if not password:
        raise _CredentialMissing(f"{path} is empty")
    return password


def _credential_via_systemd_creds(cfg: SellConfig) -> str:
    """Decrypt the sealed credential file with systemd-creds (LXC path)."""
    import subprocess
    from pathlib import Path

    credential_file = Path(cfg.escrow_credential_file)
    _check_credential_file(credential_file)
    argv = [
        "systemd-creds",
        "decrypt",
        f"--name={cfg.escrow_credential_name}",
        str(credential_file),
        "-",
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=10.0, check=False, env=subprocess_env())
    except subprocess.TimeoutExpired:
        raise _CredentialMissing("systemd-creds decrypt timed out") from None
    except OSError:
        raise _CredentialMissing("systemd-creds not available") from None
    if proc.returncode != 0:
        raise _CredentialMissing(f"systemd-creds decrypt failed rc={proc.returncode}")
    try:
        password = proc.stdout.decode()
    except UnicodeDecodeError:
        raise _CredentialMissing("systemd-creds output undecodable") from None
    if password.endswith("\n"):
        password = password[:-1]
    if not password:
        raise _CredentialMissing("systemd-creds decrypt produced empty secret")
    return password


def _escrow_credential_password(cfg: SellConfig) -> str:
    """Wallet password from the systemd credential, or sealed-file decrypt."""
    password = _credential_from_dir(cfg)
    if password is not None:
        return password
    return _credential_via_systemd_creds(cfg)


def _check_key_slot_file(path: Any, what: str) -> None:
    """The escrow wallet JSON gets the same custody check as the sealed
    credential: absolute path, owned by root or the service account, and
    readable by nobody else (#3358 — only the credential file was checked,
    the key slot itself was not)."""
    import stat
    from pathlib import Path

    path = Path(path)
    if not path.is_absolute():
        raise _CredentialMissing(f"{what} path not absolute")
    try:
        st = path.stat()
    except OSError:
        raise _CredentialMissing(f"{what} file missing or unreadable") from None
    if st.st_uid not in (0, os.geteuid()):
        raise _CredentialMissing(f"{what} file not owned by root or the service user")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise _CredentialMissing(f"{what} file mode not 0600")


def _load_escrow_key(cfg: SellConfig) -> Any:
    """Decrypt the escrow key slot and return the private key object.

    Mirrors aitbc_ops_signer.signer._load_wallet/_private_key, tightened for
    the escrow slot (#3358): the wallet JSON must be owner-only 0600, and
    ``private_key`` must be a ``decrypt_value``-sealed dict — a plaintext
    hex key in the slot is refused outright. The decrypted key exists only
    inside the caller's frame.
    """
    from pathlib import Path

    from aitbc.security.encryption import decrypt_value
    from eth_keys import keys as eth_keys

    wallet_path = Path(cfg.escrow_wallet_path)
    _check_key_slot_file(wallet_path, "escrow wallet")
    data: dict[str, Any] = json.loads(wallet_path.read_text())
    priv = data.get("private_key")
    if not isinstance(priv, dict):
        raise ValueError("escrow wallet private_key must be credential-sealed — plaintext key material refused")
    hexkey = decrypt_value(priv, _escrow_credential_password(cfg))
    hexkey = hexkey[2:] if hexkey.startswith("0x") else hexkey
    key = eth_keys.PrivateKey(bytes.fromhex(hexkey))
    derived = key.public_key.to_checksum_address()
    if canonical_address(derived).lower() != cfg.escrow_address.lower():
        raise ValueError("escrow key slot does not derive to AIT_SELL_ESCROW")
    return key


def _validate_escrow_key(cfg: SellConfig) -> str | None:
    """Confirm the key slot loads and derives to AIT_SELL_ESCROW."""
    try:
        _load_escrow_key(cfg)
    # probe containment — unusable key reported, never raised
    except Exception as e:  # noqa: BLE001
        return f"escrow key slot unusable: {e}"
    return None


def _ensure_db() -> None:
    global _db_initialized
    if not _db_initialized:
        init_db()
        _db_initialized = True


async def _chain_height() -> int:
    """Current sealed chain height from the AITBC RPC."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/height")
        resp.raise_for_status()
        data = resp.json()
    return int(data.get("height", 0))


# /rpc/transactions clamps ``limit`` server-side to at most 500 rows and an
# omitted/0 limit now yields only the newest 100 (#1057/#2632). The escrow
# scan contract is "everything since the last poll, plus a bounded
# re-check window" — paging backwards with ``before_id`` cursors (the
# withdraw lane's #2918 pattern) restores coverage without re-walking
# history: a persisted transaction_id high-water mark bounds the steady
# state, a bounded window below it catches reorgs and in-place status
# flips, and an owed-before_id cursor drains any tail a page cap or a
# first-run oversized history leaves behind (#3349).
_ESCROW_TX_PAGE_SIZE = 500
# 200 pages = 100k escrow-touching transfers per fetch — orders of
# magnitude beyond real per-poll volume. Hitting the cap no longer fails
# the scan: the owed cursor records the unscanned tail and the next poll
# drains it, so a dust-spam burst can never halt the lane permanently.
_ESCROW_TX_MAX_PAGES = 200
# Steady-state re-check window below the high-water mark, counted in
# escrow-touching rows: enough to absorb a reorg's delete+reseat and any
# in-place status upgrade (rejected->confirmed keeps its transaction_id)
# without re-reading history.
_ESCROW_SCAN_RECHECK_ROWS = 2_000
# Owed-history drain budget per poll (40 pages = 20k rows) — a first-run
# or flood-truncated tail drains over subsequent polls instead of
# blocking the recent window.
_ESCROW_SCAN_BACKLOG_PAGES = 40
# Read-only probes (_find_escrow_outflow, _lock_sender) that miss inside
# the scan window continue this many pages deeper looking for their one
# target before giving the row back to the nonce/ledger logic.
_ESCROW_DEEP_MAX_PAGES = 40

_ESCROW_SCAN_HW_KEY = "escrow_transfer_scan_high_water"
_ESCROW_SCAN_OWED_KEY = "escrow_transfer_scan_owed_before_id"


def _monitor_state_int(key: str) -> int | None:
    from .bridge_db import get_monitor_state

    raw = get_monitor_state(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _escrow_scan_high_water() -> int | None:
    """Highest transaction_id the escrow scan has observed (None = never)."""
    return _monitor_state_int(_ESCROW_SCAN_HW_KEY)


def _escrow_scan_owed() -> int | None:
    """Deepest ``before_id`` the escrow scan still owes a first pass, or
    None when every known row has been offered to the lanes."""
    return _monitor_state_int(_ESCROW_SCAN_OWED_KEY)


def _set_escrow_scan_state(high_water: int | None, owed: int | None) -> None:
    from .bridge_db import set_monitor_state

    set_monitor_state(_ESCROW_SCAN_HW_KEY, None if high_water is None else str(high_water))
    set_monitor_state(_ESCROW_SCAN_OWED_KEY, None if owed is None else str(owed))


async def _fetch_transfers_page(address: str, *, limit: int, before_id: int | None = None) -> list[dict[str, Any]]:
    """One newest-first page of TRANSFERs touching ``address``."""
    params: dict[str, str | int] = {
        "transaction_type": "TRANSFER",
        "address": address,
        "limit": limit,
    }
    if before_id is not None:
        params["before_id"] = before_id
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transactions", params=params)
        resp.raise_for_status()
        data = resp.json()
    txs = data.get("transactions", data) if isinstance(data, dict) else data
    return cast(list[dict[str, Any]], txs) if isinstance(txs, list) else []


def _escrow_page_min_id(page: list[dict[str, Any]]) -> int:
    """Lowest ``transaction_id`` in a page — every row must carry one, or
    the page cannot be paged past and the scan must fail closed."""
    ids = [i for i in (t.get("transaction_id") for t in page) if isinstance(i, int) and not isinstance(i, bool)]
    if len(ids) != len(page):
        raise RuntimeError(
            "escrow transfer page is missing transaction_id — cannot page backwards; refusing a possibly-truncated scan"
        )
    return min(ids)


async def _fetch_transfers_scan(address: str) -> list[dict[str, Any]]:
    """This poll's escrow-transfer window — cursor-bounded (#3349).

    Three regions, all newest-first ``before_id`` paging that terminates
    on an *empty* page (``no more rows``), never on a short page — the
    server's clamp may sit below the requested size, so only an empty
    page proves the bottom:

    1. Owed backlog — when ``escrow_transfer_scan_owed_before_id`` is set
       (a first run or a cap-truncated tail), up to
       ``_ESCROW_SCAN_BACKLOG_PAGES`` pages drain it per poll.
    2. Recent window — every row newer than the persisted high-water
       mark, plus ``_ESCROW_SCAN_RECHECK_ROWS`` rows below it for reorgs
       and in-place upgrades.
    3. Bottom — an empty page ends either walk; ``_ESCROW_TX_MAX_PAGES``
       bounds each walk and a cap-hit persists the owed cursor instead of
       raising, so the lane can never halt permanently on history size.

    Cursor state is written only after both walks return — a mid-fetch
    RPC failure persists nothing and the next poll simply re-covers the
    same window.
    """
    hw = _escrow_scan_high_water()
    owed = _escrow_scan_owed()
    rows: list[dict[str, Any]] = []
    max_seen = hw or 0

    # Phase 1 — owed backlog (oldest region first; bounded per poll).
    if owed is not None:
        owed, max_seen = await _drain_escrow_backlog(address, owed, rows, max_seen)

    # Phase 2 — recent window from the top.
    floor, covered, max_seen = await _fetch_escrow_window(address, hw, rows, max_seen)
    if not covered and (hw is None or owed is not None) and floor is not None:
        # Cap-hit with coverage still owed: first run (hw None) or mid-drain.
        # With hw set and no owed backlog, history was already fully covered
        # once, so a cap-hit only truncates the re-check window (bounded by
        # design) — nothing new is owed.
        owed = floor if owed is None else min(owed, floor)

    _inbox_scan_rows(address, rows)
    _set_escrow_scan_state(max_seen or None, owed)
    return rows


def _inbox_scan_rows(address: str, rows: list[dict[str, Any]]) -> None:
    """#5019: record every sealed inflow into the durable scan inbox BEFORE
    the cursor moves. The scan window is only a discovery mechanism after
    this — a lock left for later (seal depth, endpoint refusal, a handler
    exception) is retried from the inbox by whichever lane owns it, and a
    lane that never even saw the row (the shared cursor moved past it on
    another lane's poll) still consumes it. Only sealed-confirmed inflows
    qualify: nothing has moved for an unsealed or apply-failed tx, and the
    re-check window covers in-flight seal upgrades as before."""
    import json as _json

    entries: list[tuple[str, str, int | None]] = []
    seen: set[str] = set()
    for tx in rows:
        recipient = tx.get("recipient") or tx.get("to") or ""
        if recipient.lower() != address.lower():
            continue
        if not wdm.tx_sealed_confirmed(tx):
            continue
        tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
        if not tx_hash or tx_hash in seen:
            continue
        seen.add(tx_hash)
        tid = tx.get("transaction_id")
        entries.append((tx_hash, _json.dumps(tx, sort_keys=True), tid if isinstance(tid, int) else None))
    # Fail closed: an inbox write failure must propagate so the cursor is
    # never written — the scan re-covers the same window next poll and the
    # rows are inboxed then. Swallowing it would advance the cursor past
    # rows nobody recorded — exactly the defect this table exists to close.
    upsert_escrow_scan_inbox(entries)


async def _drain_escrow_backlog(address: str, owed: int, rows: list[dict[str, Any]], max_seen: int) -> tuple[int | None, int]:
    """Phase 1 of ``_fetch_transfers_scan`` — drain up to
    ``_ESCROW_SCAN_BACKLOG_PAGES`` pages below the owed ``before_id``.
    Returns the new owed cursor (None when the empty page proves the
    backlog fully drained) and the highest transaction_id seen."""
    before_id = owed
    for _ in range(_ESCROW_SCAN_BACKLOG_PAGES):
        page = await _fetch_transfers_page(address, limit=_ESCROW_TX_PAGE_SIZE, before_id=before_id)
        if not page:
            return None, max_seen  # bottom reached — backlog fully drained
        rows.extend(page)
        before_id = _escrow_page_min_id(page)
        for t in page:
            tid = t.get("transaction_id")
            if isinstance(tid, int) and not isinstance(tid, bool) and tid > max_seen:
                max_seen = tid
    return before_id, max_seen


async def _fetch_escrow_window(
    address: str, hw: int | None, rows: list[dict[str, Any]], max_seen: int
) -> tuple[int | None, bool, int]:
    """Phase 2 of ``_fetch_transfers_scan`` — page from the top until the
    empty page (bottom), the re-check window below ``hw`` is covered, or
    ``_ESCROW_TX_MAX_PAGES`` caps the walk. Returns ``(floor, covered,
    max_seen)``: ``floor`` is the deepest page's min transaction_id (None
    when the very first page was empty), ``covered`` is False only when
    the page cap hit — the caller decides whether that tail is owed."""
    before_id: int | None = None
    page_min: int | None = None
    recheck = 0
    for _ in range(_ESCROW_TX_MAX_PAGES):
        page = await _fetch_transfers_page(address, limit=_ESCROW_TX_PAGE_SIZE, before_id=before_id)
        if not page:
            return page_min, True, max_seen  # empty page — reached the bottom
        rows.extend(page)
        page_min = _escrow_page_min_id(page)
        before_id = page_min
        for t in page:
            tid = t.get("transaction_id")
            if isinstance(tid, int) and not isinstance(tid, bool):
                if tid > max_seen:
                    max_seen = tid
                if hw is not None and tid <= hw:
                    recheck += 1
        if hw is not None and page_min <= hw and recheck >= _ESCROW_SCAN_RECHECK_ROWS:
            return page_min, True, max_seen  # window covered — steady state
    return page_min, False, max_seen


def _escrow_window_floor(txs: list[dict[str, Any]]) -> int | None:
    """Lowest ``transaction_id`` in a fetched window — the ``before_id`` a
    deep continuation (``_fetch_escrow_below``) resumes from. None when the
    window is empty."""
    ids = [t.get("transaction_id") for t in txs]
    valid = [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    return min(valid) if valid else None


async def _fetch_escrow_below(
    address: str, before_id: int, *, max_pages: int = _ESCROW_DEEP_MAX_PAGES
) -> list[dict[str, Any]]:
    """Deep continuation for read-only probes that missed inside the scan
    window — pages strictly older than ``before_id`` until an empty page,
    ``max_pages``, or the target is found by the caller. Cursor-free: the
    probe's coverage claim is the scan's, not this walk's."""
    rows: list[dict[str, Any]] = []
    for _ in range(max_pages):
        page = await _fetch_transfers_page(address, limit=_ESCROW_TX_PAGE_SIZE, before_id=before_id)
        if not page:
            break
        rows.extend(page)
        before_id = _escrow_page_min_id(page)
    return rows


async def _fetch_tx_by_hash(tx_hash: str) -> dict[str, Any] | None:
    """Canonical view of a single AIT tx, or None if the chain no longer
    seals it (#2889 — the sell lane's reorg recheck; same endpoint shape as
    the withdrawal lane's ``_fetch_withdraw_tx``)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transaction/{tx_hash}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


async def _fetch_block_by_height(height: int) -> dict[str, Any] | None:
    """Block header+txs at ``height`` — carries ``timestamp``/``hash``
    (#3360: the sell lane's quote-expiry seal-time reference)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/block/{int(height)}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


# #5151: absence evidence is only as good as the witness's sync state. A
# node still catching up answers 404 for every lock sealed above its height
# — and it answers consistently: the write-off probes run seconds apart
# while one block takes ~70s, so repetition proves nothing about liveness.
# The only sync-independent competence check available is the age of the
# node's newest sealed block against the wall clock: a synced node's tip is
# never much older than one block interval, so anything beyond this budget
# means the node is behind (or the chain itself has stalled — either way it
# cannot witness absence). Generous enough that a healthy node never trips
# it: refusal is the cheap direction, a false acceptance strands escrow.
_NODE_TIP_MAX_BLOCK_AGE_S = 180.0


async def _node_tip_block_age_s() -> float | None:
    """Age of the node's newest sealed block in seconds — None when the
    height or block read fails or the timestamp is unparseable. Callers
    treat None as 'cannot prove competence' and fail closed."""
    try:
        height = await _chain_height()
        block = await _fetch_block_by_height(height)
    # any unreadable tip reads as incompetence — the caller fails closed
    except Exception:  # noqa: BLE001
        return None
    if not block:
        return None
    try:
        # #5226: parse_block_time, not parse_stored — block times are UTC
        # even when the wire shape is zoneless; parse_stored reads naive as
        # host-local, which on a non-UTC host ages every tip by the host's
        # offset and turns the write-off gate into a permanent refusal.
        seal = parse_block_time(block.get("timestamp"))
    except (TypeError, ValueError):
        return None
    return (utc_now() - seal).total_seconds()


async def _account_view(address: str) -> tuple[int, Decimal]:
    """(nonce, balance in AIT) from the AITBC RPC in one call. A 404 (the
    account has no on-chain record yet) reads as zero.

    #3044: both fields parse strictly — the nonce feeds escrow sweep
    signatures and the balance feeds the fee-float gate, so a malformed
    200 must raise (callers contain per-row/per-poll) rather than
    fabricate a 0 that signs a doomed envelope or misjudges the float.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/account/{address}")
        if resp.status_code == 404:
            return 0, Decimal("0")
        resp.raise_for_status()
        data = resp.json()
    nonce, balance_units = require_account_view(data, address=address)
    return nonce, units_to_ait(balance_units)


# ---------------------------------------------------------------------------
# Lock scan
# ---------------------------------------------------------------------------


def _funding_sources() -> set[str]:
    """AIT addresses whose sends to the escrow are float top-ups (seed for
    sweep fees / operating balance), never sell locks. Comma-separated,
    case-insensitive — mirrors BRIDGE_FUNDING_SOURCES on the ETH side."""
    raw = os.getenv("SELL_ESCROW_FUNDING_SOURCES", "")
    return {a.strip().lower() for a in raw.split(",") if a.strip()}


# sqlite rowids are signed int64 — a positive integer beyond this can never
# be an order id, and binding it in a query raises OverflowError (#5149).
_SQLITE_INT64_MAX = 9223372036854775807


def exchange_order_id(payload_value: Any) -> int | None:
    """The exchange order id a ``payload.sell_quote`` value names — a
    *positive* int or an all-digit string parsing > 0 — else None.

    #3050: this is the single arbitration rule both escrow lanes share.
    Order ids are positive sqlite rowids, and the exchange lane's
    ``-order_id`` refund ref_id namespace aliases ``+order_id`` for
    non-positive ids (#2892), so 0/negative values can never be order ids.
    A JSON int ``0``/negative or digit string ``"0"`` therefore falls
    through to the sell lane, whose unmatched-lock path orphan-refunds it.
    Before the rules were aligned the sell lane ceded *every* digit-ish
    value to the exchange lane while the exchange lane rejected the
    non-positive ones — such a lock was claimed by neither lane and its
    AIT stranded in escrow with no refund and no alert."""
    if isinstance(payload_value, bool):
        return None
    if isinstance(payload_value, int):
        return payload_value if 0 < payload_value <= _SQLITE_INT64_MAX else None
    if isinstance(payload_value, str) and payload_value.isdigit():
        # #5149: sender-controlled content must never raise here — str.isdigit
        # accepts unicode digits int() rejects ("²" passes isdigit, raises in
        # int), and an unbounded integer overflows sqlite's int64 rowid
        # downstream. Either shape is simply not an order id: the value falls
        # through to the sell lane's ordinary unmatched-lock handling and the
        # inbox row completes in one pass instead of retrying forever.
        try:
            parsed = int(payload_value)
        except ValueError:
            return None
        return parsed if 0 < parsed <= _SQLITE_INT64_MAX else None
    return None


def _exchange_lock_lane(quote_value: Any, ait_tx_hash: str | None = None) -> bool:
    """True when ``payload.sell_quote`` names an exchange order — decided
    by the *same* ``exchange_order_id`` rule the settlement lane's intake
    applies, so the two lanes can never disagree about ownership (#3050).

    #3343: ownership is durable data, not the env flag. With the flag on,
    every positive order id belongs to the exchange lane (its scan marks
    each processed lock in ``exchange_monitor_marks``). With the flag off
    the lane still yields any lock the exchange side already ledgered —
    an ``exchange_monitor_marks`` ``lock:<tx_hash>`` row — because those
    locks were settled or refunded by the exchange lane and an orphan
    refund here would pay the same AIT twice. A positive order id with no
    exchange mark and the flag off falls through to the quote lookup like
    before (the exchange lane never claimed it; the orphan path returns
    the sender's funds)."""
    if exchange_order_id(quote_value) is None:
        return False
    if os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() == "true":
        return True
    return ait_tx_hash is not None and monitor_mark(f"lock:{ait_tx_hash}") is not None


def _inbox_alert_depth() -> int:
    """Backlog depth at which the inbox alert fires — env-tunable, default
    100: far below the 500-row consumption window, far above ordinary
    one-pass churn."""
    try:
        return max(1, int(os.getenv("ESCROW_INBOX_ALERT_DEPTH", "100")))
    except ValueError:
        return 100


def alert_escrow_inbox_backlog(lane: str) -> None:
    """#5149: surface a piling inbox before it becomes the auditor's
    starvation shape. Depth over the threshold or an oldest-undone row
    older than an hour both mean rows are persistently unhandleable — the
    backoff keeps newer locks flowing, but the backlog itself needs an
    operator eye. Fires once per poll while the condition holds; the log
    line carries the lane, the depth, and the oldest row's age.
    """
    try:
        depth, age_seconds = escrow_inbox_backlog(lane)
    except Exception as e:  # noqa: BLE001
        logger.warning("escrow inbox backlog probe failed for %s lane: %s", lane, e)
        return
    threshold = _inbox_alert_depth()
    if depth >= threshold:
        logger.critical(
            "ESCROW-INBOX-BACKLOG: %s lane holds %s undone rows (threshold %s, oldest age %ss) — "
            "persistently unhandleable rows are piling up; newer locks still flow through the backoff "
            "window, but the backlog itself needs operator review",
            lane,
            depth,
            threshold,
            int(age_seconds) if age_seconds is not None else "unknown",
        )
    elif age_seconds is not None and age_seconds >= 3600:
        logger.warning(
            "escrow inbox %s lane: oldest undone row is %ss old across %s rows — rows are failing "
            "persistently; check the scan error lines",
            lane,
            int(age_seconds),
            depth,
        )


async def _scan_escrow_locks(cfg: SellConfig) -> dict[str, int]:
    """Record confirmed TRANSFERs to the escrow address as sell locks.

    The fetch is cursor-bounded (``_fetch_transfers_scan``) but only feeds
    the durable scan inbox (#5019): handling consumes ``escrow_scan_inbox``
    rows pending for this lane, so a lock that could not be handled at
    first sight — or one this lane never saw because the shared cursor
    moved past it on another lane's poll — is retried from the inbox row
    instead of the volatile re-check window. A row leaves the pending set
    when its classification completes; classification is content-
    deterministic, so a completed pass is terminal for this lane.
    """
    await _fetch_transfers_scan(cfg.escrow_address)
    funding = _funding_sources()
    scanned = 0
    recorded = 0
    alert_escrow_inbox_backlog("sell")
    for tx in get_escrow_inbox_pending("sell"):
        tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
        if tx_hash:
            # the attempt lands BEFORE handling — a crash-poison row must
            # still advance its backoff instead of hot-looping every poll
            record_escrow_inbox_attempt("sell", tx_hash)
        try:
            candidate, did_record = await _handle_escrow_lock_tx(cfg, tx, funding)
        # row containment — one bad tx must not strand the scan tail; the
        # inbox row stays pending and is retried next poll
        except Exception as e:  # noqa: BLE001
            logger.error("Sell lock scan failed on tx %s: %s", tx_hash, e)
            continue
        scanned += int(candidate)
        recorded += int(did_record)
        if tx_hash:
            mark_escrow_inbox_done("sell", tx_hash)
    return {"scanned": scanned, "recorded": recorded}


async def _restore_window_review_error(tx: dict[str, Any]) -> str | None:
    """#5092 startup-window catch-all: the lock's chain-seal time inside the
    restore window means the original timeline's payment status is genuinely
    undecidable — the scan gates' exact-shape evidence can miss drifted
    amounts, and an unknown quote may be a restore artifact rather than true
    orphanhood. Such locks are born into operator review instead of paying
    (or refunding) by themselves. The seal time is the lock block's chain
    timestamp — never local observation time, which a restore rewrites. An
    unreadable block raises: the scan containment defers the inbox row to
    the next poll (undecidable is the transient shape, never a reason to
    skip the check)."""
    from .bridge_restore_window import in_restore_window

    height = int(tx.get("block_height") or 0)
    block = await _fetch_block_by_height(height)
    if not block:
        raise RuntimeError(f"restore-window check: lock block {height} unreadable")
    raw_ts = block.get("timestamp")
    seal_dt = parse_block_time(str(raw_ts)) if raw_ts else None
    if seal_dt is None:
        raise RuntimeError(f"restore-window check: lock block {height} has no readable timestamp")
    if not in_restore_window(seal_dt.timestamp()):
        return None
    return (
        "restore-window lock: sealed between the ledger's last write and this service start — "
        "payment status undecidable (restore suspected); held for operator review, "
        "never auto-paid or auto-refunded"
    )


async def _restore_window_adjustment(tx: dict[str, Any], error: str | None) -> tuple[str, str | None]:
    """(status, error) the window check yields for a new lock row — the
    normal-pair passthrough outside the window, the machine-terminal hold
    inside it. Extracted so the intake's branch count stays under the
    complexity ratchet; the semantics live in _restore_window_review_error."""
    window_error = await _restore_window_review_error(tx)
    if window_error is None:
        return "", error
    # the machine-terminal operator-gated status — never plain
    # needs_review, whose resume pass resolves intent-less rows as
    # never-broadcast and refunds them (see bridge_release_gate).
    return "needs_review_sweep", (f"{window_error} ({error})" if error else window_error)


def _lock_tx_admission(cfg: SellConfig, tx: dict[str, Any], funding: set[str]) -> tuple[bool, bool] | None:
    """The intake's admissibility early-returns as one verdict — None when
    the tx is a new escrow inflow this lane must ledger, otherwise the
    (candidate, recorded) pair the handler returns unchanged. Extracted
    for the complexity ratchet; each branch's semantics is unchanged."""
    recipient = tx.get("recipient") or tx.get("to") or ""
    if recipient.lower() != cfg.escrow_address.lower():
        return False, False
    if not wdm.tx_sealed_confirmed(tx):
        return False, False  # not sealed, or sealed-but-failed — no value moved (#1916)
    ait_tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
    if not ait_tx_hash:
        return False, False
    sender = tx.get("sender") or tx.get("from") or ""
    if sender.lower() in funding:
        return False, False  # operator seed/float top-up — not a sell lock
    if get_sell_lock_by_ait_tx_hash(ait_tx_hash):
        return True, False
    return None


async def _handle_escrow_lock_tx(cfg: SellConfig, tx: dict[str, Any], funding: set[str]) -> tuple[bool, bool]:
    """Classify and ledger one escrow-touching tx. Returns
    ``(candidate, recorded)`` — candidate counts rows that are sealed
    escrow inflows from a non-funding sender (the ``scanned`` stat),
    recorded counts newly inserted sell locks."""
    admission = _lock_tx_admission(cfg, tx, funding)
    if admission is not None:
        return admission
    ait_tx_hash = tx.get("tx_hash") or tx.get("hash") or ""
    sender = tx.get("sender") or tx.get("from") or ""

    amount_ait = units_to_ait(int(tx.get("value", 0) or 0))
    payload = tx.get("payload") or {}
    if payload.get("sell_float"):
        # Operator float top-up marked in-band — never a sell lock,
        # regardless of sender (complements the funding-source allowlist).
        return True, False
    quote_id = payload.get("sell_quote")
    if _exchange_lock_lane(quote_id, ait_tx_hash):
        # A positive order id in sell_quote belongs to the exchange
        # settlement lane (ETH-8 phase 3) — this lane owns everything
        # else, including non-positive digit-ish values the exchange
        # intake rejects, so no lock is ever ownerless (#3050).
        return True, False
    quote = get_sell_quote(str(quote_id)) if quote_id else None
    error = None
    if quote and sender.lower() != str(quote.get("shop_ait_address") or "").lower():
        # A lock is bound to the quoting shop: anyone else paying into a
        # live quote id gets the orphan path — refunded to the *actual*
        # sender, never releasing against somebody else's quote.
        quote = None
        error = "lock sender does not match quote's shop_ait_address"
    status = "locked" if quote else "orphaned"
    window_status, error = await _restore_window_adjustment(tx, error)
    if window_status:
        status = window_status
    lock_id = insert_sell_lock(
        ait_tx_hash=ait_tx_hash,
        shop_ait_address=sender,
        shop_eth_address=(quote or {}).get("shop_eth_address"),
        amount_ait=amount_ait,
        quote_id=str(quote_id) if quote_id else None,
        status=status,
        locked_height=int(tx["block_height"]),
        lock_block_hash=tx.get("block_hash"),
        error=error,
    )
    if lock_id is None:
        # ait_tx_hash dedupe or PK collision handled inside insert_sell_lock —
        # still a scanned candidate, just not a new record (#3362).
        return True, False
    logger.info(
        "Recorded sell lock %s: %s AIT from %s (quote %s)",
        ait_tx_hash,
        amount_ait,
        sender,
        quote_id or "none — orphaned",
    )
    return True, True


async def _broadcast_ait_tx(signed_tx: dict[str, Any]) -> str:
    """Submit a signed AIT transaction and return its chain tx hash."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transaction", json=signed_tx)
        response.raise_for_status()
        result = response.json()
    tx_hash = result.get("transaction_hash") or result.get("tx_hash") or ""
    if not tx_hash:
        raise ValueError(f"No tx hash returned: {result}")
    return str(tx_hash)


# ---------------------------------------------------------------------------
# Per-status handlers
# ---------------------------------------------------------------------------


def _lock_age_seconds(row: dict[str, Any]) -> float:
    locked_at = row.get("locked_at") or row.get("created_at")
    try:
        return (utc_now() - parse_stored(locked_at)).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def _expire_stale_quotes(cfg: SellConfig) -> int:
    """Mark 'quoted' rows past their expiry 'expired' — bookkeeping only —
    then purge dead quotes past the retention horizon (#3363)."""
    expired = 0
    for quote in get_sell_quotes_by_status(("quoted",)):
        try:
            if utc_now() > parse_stored(quote.get("expires_at")):
                update_sell_quote_status(str(quote["id"]), "expired")
                expired += 1
        # bad quote row skipped — expired count stays accurate
        except Exception:  # noqa: BLE001
            continue
    cutoff = (utc_now() - timedelta(seconds=cfg.quote_retention_seconds)).isoformat()
    try:
        purge_old_sell_quotes(cutoff)
    # purge failure must not kill the poll
    except Exception as e:  # noqa: BLE001
        logger.warning("Sell quote purge failed — skipping this cycle: %s", e)
    return expired


async def poll_sells_once(dedup: wdm.PollLogDedup | None = None) -> dict[str, Any]:
    """Run a single sell-escrow poll cycle."""
    dedup = wdm.PollLogDedup.ensure(dedup, logger)
    enabled, reason = sell_config_status()
    if not enabled:
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": reason}

    try:
        cfg = _sell_config()
    except ValueError as e:
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": str(e)}

    # Cheap per-poll gate: the slot's presence/ownership/mode is stat-only —
    # no decrypt, no systemd-creds spawn. Full key validation runs once at
    # startup and inside every signing call (#3358).
    try:
        _check_key_slot_file(cfg.escrow_wallet_path, "escrow wallet")
    except _CredentialMissing as e:
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": f"escrow key slot unusable: {e}"}
    # #3328: the ETH release key is preflighted too — a bad/missing key
    # must park the whole lane, not fail row-by-row into the refund path.
    release_key, release_key_error = wdm._validate_release_key()
    if not release_key:
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": release_key_error}
    if not wdm.ETH_WALLET_ADDRESS:
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": "ETH_WALLET_ADDRESS not set"}

    _ensure_db()
    _expire_stale_quotes(cfg)

    try:
        scanned = await _scan_escrow_locks(cfg)
    # failed scan skips the poll — RPC outage never drives a refund
    except Exception as e:  # noqa: BLE001
        # A failed scan means the chain view is unverifiable this poll —
        # process nothing. Deadline/orphan/refund decisions only ever run
        # on successful polls; an RPC outage can never drive a refund.
        poll_log = dedup.warning if wdm.is_transient_rpc_error(e) else dedup.error
        poll_log("Sell lock scan failed — skipping poll: %s", e)
        return {"scanned": 0, "recorded": 0, "processed": 0, "skipped": True, "reason": f"scan failed: {e}"}

    # In-flight sweeps resolve first: a sealed outflow frees the serialized
    # slot before any new sweep initiation is attempted this poll.
    open_rows = get_open_sell_locks()
    worklist = [r for r in open_rows if r["status"] in _INFLIGHT_SWEEP_STATUSES]
    worklist += [r for r in open_rows if r["status"] not in _INFLIGHT_SWEEP_STATUSES]
    processed = 0
    for row in worklist:
        try:
            await _process_sell_lock(cfg, row)
            processed += 1
        # row containment — one bad lock must not kill the drain
        except Exception as e:  # noqa: BLE001
            logger.error("Error processing sell lock %s: %s", row.get("ait_tx_hash"), e)

    return {"scanned": scanned["scanned"], "recorded": scanned["recorded"], "processed": processed, "skipped": False}


async def sell_monitor_loop() -> None:
    """Main loop for the escrowed sell monitor.

    #3350: startup validation retries with backoff instead of returning —
    ``poll_sells_once`` already skips softly on the same conditions, so a
    transient key-slot failure (credential runtime dir not ready yet,
    decrypt timeout) heals on the next attempt instead of leaving the lane
    dead until a service restart while quotes keep issuing. Liveness is
    published through ``_sell_monitor_state`` for the status document and
    the quote gate."""
    _sell_monitor_state["alive"] = True
    try:
        cfg = await _validate_startup_with_retry()
        if cfg is None:
            return  # feature disabled — nothing to monitor
        _ensure_db()
        logger.info("Starting AIT->ETH sell escrow monitor (escrow %s)", cfg.escrow_address)
        logger.info("Sell poll interval: %ss", cfg.poll_interval)

        skip_warner = wdm.PollSkipWarner(logger)
        dedup = wdm.PollLogDedup(logger)
        while True:
            if not _sell_polling_enabled:
                logger.info("Sell auto-poll disabled, sleeping")
                await asyncio.sleep(1)
                continue
            try:
                summary = await poll_sells_once(dedup)
                _sell_monitor_state["last_poll_at"] = utc_now().isoformat()
                skip_warner.note(summary, "Sell escrow monitor")
                if not summary.get("skipped"):
                    did_work = summary.get("recorded", 0) > 0 or summary.get("processed", 0) > 0
                    log = logger.info if did_work else logger.debug
                    log("Sell poll completed: %s", summary)
            # poll containment — a failed pass must not end the monitor loop
            except Exception as e:  # noqa: BLE001
                logger.error("Error in sell monitor loop: %s", e)
            for _ in range(cfg.poll_interval):
                if not _sell_polling_enabled:
                    break  # type: ignore[unreachable]
                await asyncio.sleep(1)
    finally:
        _sell_monitor_state["alive"] = False


async def _validate_startup_with_retry() -> SellConfig | None:
    """Config + escrow-key validation with exponential backoff (#3350).

    Returns the validated config, or None only when the feature was
    disabled — a permanently invalid config retries forever (the lane is
    fail-closed anyway: ``sell_config_status`` reports disabled and the
    quote gate refuses), which is strictly better than the old silent
    exit."""
    delay = _SELL_STARTUP_RETRY_INITIAL_SECONDS
    while True:
        enabled, reason = sell_config_status()
        if not enabled:
            logger.info("Sell escrow monitor disabled: %s", reason)
            return None
        try:
            cfg = _sell_config()
        except ValueError as e:
            logger.error("Sell escrow monitor config invalid: %s — retrying in %.0fs", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _SELL_STARTUP_RETRY_MAX_SECONDS)
            continue
        key_error = _validate_escrow_key(cfg)
        if not key_error:
            return cfg
        logger.error("Sell escrow monitor key slot invalid: %s — retrying in %.0fs", key_error, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, _SELL_STARTUP_RETRY_MAX_SECONDS)


def start_sell_monitoring() -> asyncio.Task[None] | None:
    """Start the sell monitor as an asyncio task — or log one clear disabled
    line and return None when unconfigured/misconfigured. Never falls back to
    another key."""
    enabled, reason = sell_config_status()
    if not enabled:
        logger.info("Sell escrow monitor disabled: %s", reason)
        return None
    try:
        _sell_config()
    except ValueError as e:
        logger.error("Sell escrow monitor refused to start: %s", e)
        return None

    try:
        return create_task_with_logging(sell_monitor_loop(), name="sell_escrow_monitor")
    except RuntimeError:
        # #3362: no fallback thread — the lane shares AIT_ESCROW_SWEEP_LOCK
        # with the exchange settlement lane and that asyncio.Lock is
        # loop-bound; a second loop in a spawned thread would split its
        # exclusion. The only caller is the app lifespan, which always has
        # a running loop; anything else is a wiring bug and must be loud.
        logger.error("No running event loop — sell escrow monitor not started")
        return None


def is_sell_polling_enabled() -> bool:
    """Return whether the sell escrow auto-poll loop is enabled."""
    return _sell_polling_enabled


def set_sell_polling_enabled(enabled: bool) -> None:
    global _sell_polling_enabled
    _sell_polling_enabled = enabled


def pending_sell_eth_reserve() -> Decimal:
    """ETH reserved by open sell locks — exposed for status endpoints."""
    return get_sell_pending_eth_reserve()
