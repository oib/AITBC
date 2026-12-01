#!/usr/bin/env python3
"""Import file-based wallets from ~/.aitbc/wallets/ into the wallet daemon."""

import base64
import json
import os
import sys
from pathlib import Path

import httpx
from aitbc_errors import AITBCError

# Expected failure surface below: daemon HTTP I/O (httpx), file/JSON decode
# (OSError/ValueError), hex/base64 decode, and data-shape errors.
# RuntimeError covers abort-style raises; genuine BaseExceptions still
# propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    AITBCError,
)

WALLET_DAEMON_URL = os.getenv("WALLET_DAEMON_URL", "http://localhost:8108")
WALLET_DIR = Path(os.getenv("WALLET_DIR") or os.getenv("AITBC_WALLET_DIR") or "/var/lib/aitbc/wallets")
IMPORT_PASSWORD = os.getenv("WALLET_IMPORT_PASSWORD")
if not IMPORT_PASSWORD:
    print("ERROR: WALLET_IMPORT_PASSWORD environment variable must be set")
    sys.exit(1)


def _auth_headers() -> dict[str, str]:
    """The daemon's /v1/wallets routes are admin-gated; it accepts
    COORDINATOR_API_KEY when WALLET_API_KEY is unset."""
    key = os.getenv("WALLET_API_KEY") or os.getenv("COORDINATOR_API_KEY", "")
    return {"X-API-Key": key} if key else {}


def import_wallets():
    if not WALLET_DIR.exists():
        print(f"Wallet directory not found: {WALLET_DIR}")
        sys.exit(1)

    # The sell-escrow slot is operated by the sell flow, not the daemon's
    # wallet set — main.py's startup import excludes it for the same reason
    # (#3300).
    sell_escrow_wallet = os.getenv("SELL_ESCROW_WALLET_PATH", "/var/lib/aitbc/wallets/ait-sell-escrow.json")
    non_import_paths = {Path(sell_escrow_wallet).expanduser().resolve()} if sell_escrow_wallet else set()
    wallet_files = [path for path in WALLET_DIR.glob("*.json") if path.resolve() not in non_import_paths]
    if not wallet_files:
        print(f"No wallet files found in {WALLET_DIR}")
        sys.exit(0)

    print(f"Found {len(wallet_files)} wallet(s) in {WALLET_DIR}")

    _wait_for_daemon()

    # Check existing wallets
    existing = set()
    try:
        r = httpx.get(f"{WALLET_DAEMON_URL}/v1/wallets", timeout=5, headers=_auth_headers())
        for w in r.json().get("items", []):
            existing.add(w["wallet_id"])
    except _OPS_ERRORS:
        existing = set()

    imported = 0
    skipped = 0
    failed = 0

    for wallet_file in wallet_files:
        outcome = _import_wallet_file(wallet_file, existing)
        if outcome == "imported":
            imported += 1
        elif outcome == "skipped":
            skipped += 1
        else:
            failed += 1

    print(f"\nDone: {imported} imported, {skipped} skipped, {failed} failed")


def _wait_for_daemon() -> None:
    """Poll the daemon health endpoint until it answers or retries run out."""
    import time

    max_retries = 10
    retry_delay = 1

    for attempt in range(max_retries):
        try:
            r = httpx.get(f"{WALLET_DAEMON_URL}/health", timeout=5)
            r.raise_for_status()
            print(f"Daemon healthy: {r.json()}")
            break
        except _OPS_ERRORS as e:
            if attempt < max_retries - 1:
                print(f"Daemon not ready, retrying in {retry_delay}s... (attempt {attempt + 1}/{max_retries})")
                time.sleep(retry_delay)
            else:
                print(f"Daemon not available at {WALLET_DAEMON_URL} after {max_retries} attempts: {e}")
                sys.exit(1)


def _file_import_passwords() -> list[str]:
    """Candidate passwords for decrypting encrypted wallet files, deduped.

    Mirrors wallet_app.main._file_import_passwords (#3300)."""
    passwords = []
    for env_name in [
        "WALLET_FILE_PASSWORD",
        "AITBC_WALLET_PASSWORD",
        "WALLET_IMPORT_PASSWORD",
    ]:
        val = os.getenv(env_name)
        if val and val not in passwords:
            passwords.append(val)
    return passwords


def _decrypt_private_key(raw_private_key: dict, wallet_name: str) -> str | None:
    """Try each configured file password against an encrypted private_key
    dict; None (already reported) when none decrypts it."""
    from aitbc.security.encryption import decrypt_value

    for file_password in _file_import_passwords():
        try:
            return decrypt_value(raw_private_key, file_password)
        except _OPS_ERRORS:
            continue
    print(f"  ERROR {wallet_name}: failed to decrypt private_key with any configured file password")
    return None


def _import_wallet_file(wallet_file: Path, existing: set) -> str:
    """Import one wallet file into the daemon.

    Returns ``"imported"``, ``"skipped"`` or ``"failed"``."""
    from aitbc.utils.chain_id import resolve_chain_id

    try:
        with open(wallet_file) as f:
            data = json.load(f)

        wallet_id = data.get("wallet_id") or wallet_file.stem
        address = data.get("address", "")
        raw_private_key = data.get("private_key", "")
        if isinstance(raw_private_key, dict):
            raw_private_key = _decrypt_private_key(raw_private_key, wallet_file.name)
            if raw_private_key is None:
                return "failed"
        if not isinstance(raw_private_key, str):
            print(f"  ERROR {wallet_file.name}: private_key is not a string (got {type(raw_private_key).__name__})")
            return "failed"
        # Strip a literal '0x'/'0X' prefix only. str.lstrip() treats its
        # argument as a set of characters to strip, not a fixed prefix, so
        # the previous .lstrip("0x") silently dropped any leading '0' or
        # 'x' characters -- e.g. "0x00ab..." became "ab...", corrupting a
        # key that legitimately starts with zero bytes (#3300).
        private_key_hex = raw_private_key[2:] if raw_private_key[:2] in ("0x", "0X") else raw_private_key
        chain_id = data.get("chain_id") or resolve_chain_id()

        if wallet_id in existing:
            print(f"  SKIP  {wallet_id} (already in daemon)")
            return "skipped"

        if not private_key_hex:
            print(f"  SKIP  {wallet_id} (no private key)")
            return "skipped"

        # Encode private key as base64 (daemon expects base64)
        private_key_bytes = bytes.fromhex(private_key_hex)
        secret_b64 = base64.b64encode(private_key_bytes).decode()

        payload = {
            "wallet_id": wallet_id,
            "chain_id": chain_id,
            "password": IMPORT_PASSWORD,
            "secret_key": secret_b64,
            "metadata": {
                "address": address,
                "imported_from": str(wallet_file),
                "original_address": address,
            },
        }

        r = httpx.post(f"{WALLET_DAEMON_URL}/v1/wallets", json=payload, timeout=10, headers=_auth_headers())
        if r.status_code in (200, 201):
            result = r.json()
            result.get("wallet", {})
            print(f"  OK    {wallet_id} (address={address})")
            return "imported"
        # 400+"already exists" is the pre-#3298 duplicate signal; 409
        # wallet_exists is the current one — accept both (#3300).
        if (r.status_code == 400 and "already exists" in r.text) or r.status_code == 409:
            print(f"  SKIP  {wallet_id} (already exists)")
            return "skipped"
        print(f"  FAIL  {wallet_id}: {r.status_code} {r.text}")
        return "failed"

    except _OPS_ERRORS as e:
        print(f"  ERROR {wallet_file.name}: {e}")
        return "failed"


if __name__ == "__main__":
    import_wallets()
