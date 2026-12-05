#!/usr/bin/env python3
"""
Unified Genesis Block and Wallet Generation

This script combines genesis block creation with genesis wallet generation,
connected to the wallet service for proper key management and storage.

Uses secp256k1 (Ethereum-style) key generation with 0x-prefixed checksum
addresses, compatible with the blockchain node's transaction signature
verifier (Bug 4 fix) and the shared TransactionService signer (A1).

Usage:
    python3 unified_genesis.py --chain-id ait-mainnet --create-wallet
    python3 unified_genesis.py --chain-id ait-mainnet --force
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Make the repo root and the blockchain-node source tree available when this
# script is invoked directly without PYTHONPATH (typical for live genesis resets).
_repo_root = Path(__file__).resolve().parents[3]
_added_paths = [str(_repo_root / "apps" / "blockchain-node" / "src"), str(_repo_root)]
for _p in _added_paths:
    sys.path.insert(0, _p)

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from eth_account import Account
from eth_keys import keys

from aitbc.utils import reset_guard
from aitbc.utils.units import units_to_ait

try:
    from aitbc_chain.database import init_db
except ImportError:
    init_db = None  # type: ignore[assignment]

# Undo the import-time path extension: importing this script (as the wal3
# tests do) must not leak entries into the caller's sys.path — a positional
# pop() here removed an unrelated entry downstream (#567).
for _p in _added_paths:
    try:
        sys.path.remove(_p)
    except ValueError:
        pass
del _added_paths, _p


def compute_block_hash(height: int, parent_hash: str, timestamp: datetime, chain_id: str = "ait-mainnet") -> str:
    """Compute block hash"""
    hash_input = f"{height}{parent_hash}{timestamp.isoformat()}{chain_id}".encode()
    return hashlib.sha256(hash_input).hexdigest()


def create_genesis_wallet(password: str = None, chain_id: str = "ait-mainnet") -> dict[str, str]:
    """Create genesis wallet with secure random secp256k1 private key"""
    # Generate secp256k1 keypair via eth-account
    account = Account.create()
    private_key_hex = account.key.hex()  # 64 hex chars, no 0x prefix
    address = account.address  # 0x-prefixed checksum address
    public_key_hex = keys.PrivateKey(bytes(account.key)).public_key.to_hex()
    private_key_bytes = bytes.fromhex(private_key_hex)

    # Generate password if not provided
    if not password:
        password = secrets.token_urlsafe(32)

    # Encrypt private key with password
    salt = secrets.token_bytes(16)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
    )
    key = kdf.derive(password.encode())

    # Encrypt using AES-GCM
    aesgcm = AESGCM(key)
    nonce = secrets.token_bytes(12)
    ciphertext = aesgcm.encrypt(nonce, private_key_bytes, None)

    # Create wallet data
    wallet_data = {
        "address": address,
        "public_key": public_key_hex,
        "crypto": {
            "kdf": "pbkdf2",
            "kdfparams": {"salt": salt.hex(), "c": 100000, "dklen": 32, "prf": "hmac-sha256"},
            "cipher": "aes-256-gcm",
            "cipherparams": {"nonce": nonce.hex()},
            "ciphertext": ciphertext.hex(),
        },
        "keytype": "secp256k1",
        "version": 1,
    }

    return {
        "wallet": wallet_data,
        "address": address,
        "public_key": public_key_hex,
        "private_key": private_key_hex,
        "password": password,
    }


def create_genesis_block(chain_id: str, proposer: str, timestamp: datetime = None) -> dict[str, Any]:
    """Create genesis block"""
    if not timestamp:
        timestamp = datetime.now(UTC)

    parent_hash = "0x00"
    genesis_hash = compute_block_hash(0, parent_hash, timestamp, chain_id)

    genesis_block = {
        "height": 0,
        "hash": genesis_hash,
        "parent_hash": parent_hash,
        "proposer": proposer,
        "timestamp": timestamp.isoformat(),
        "tx_count": 0,
        "chain_id": chain_id,
        "state_root": "0x00",
        "metadata": {"chain_type": "mainnet", "purpose": "production", "consensus_algorithm": "poa"},
    }

    return genesis_block


def create_genesis_allocations(genesis_address: str, additional_allocations: list[dict] = None) -> list[dict]:
    """Create genesis allocations including genesis wallet"""
    allocations = [
        {
            "address": genesis_address,
            "balance": 36000000000000000,  # 1 billion AIT for genesis (36 quadrillion compute-units)
            "nonce": 0,
        }
    ]

    if additional_allocations:
        allocations.extend(additional_allocations)

    return allocations


def save_genesis_wallet(wallet_data: dict, keystore_path: Path, password: str):
    """Save genesis wallet to keystore"""
    keystore_path.parent.mkdir(parents=True, exist_ok=True)

    # Both files carry secrets (encrypted keystore + the password that opens
    # it): create them 0o600 — the old write-then-chmod left a umask window,
    # and the keystore had no chmod at all.
    fd = os.open(keystore_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # tighten pre-existing loose files
    with os.fdopen(fd, "w") as f:
        json.dump(wallet_data, f, indent=2)

    # Save password securely
    password_path = keystore_path.parent / ".genesis_password"
    fd = os.open(password_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # tighten pre-existing loose files
    with os.fdopen(fd, "w") as f:
        f.write(password)


def save_genesis_json(genesis_block: dict, allocations: list[dict], genesis_path: Path):
    """Save genesis configuration to JSON file"""
    genesis_path.parent.mkdir(parents=True, exist_ok=True)

    genesis_config = {"chain_id": genesis_block["chain_id"], "block": genesis_block, "allocations": allocations}

    with open(genesis_path, "w") as f:
        json.dump(genesis_config, f, indent=2)


def initialize_genesis_database(genesis_block: dict, allocations: list[dict], db_path: Path):
    """Initialize blockchain database with genesis data"""
    import sqlite3

    try:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        cursor = conn.cursor()

        # Check if genesis block already exists
        cursor.execute("SELECT * FROM block WHERE height=0 AND chain_id=?", (genesis_block["chain_id"],))
        existing = cursor.fetchone()

        if existing:
            print("⚠️  Genesis block already exists in database")
            return False

        # Create genesis block
        cursor.execute(
            """INSERT INTO block (height, hash, parent_hash, proposer, timestamp, tx_count, chain_id, state_root, signature)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                genesis_block["height"],
                genesis_block["hash"],
                genesis_block["parent_hash"],
                genesis_block["proposer"],
                genesis_block["timestamp"],
                genesis_block["tx_count"],
                genesis_block["chain_id"],
                genesis_block.get("state_root", "0x00"),
                genesis_block.get("signature", ""),
            ),
        )

        # Create genesis accounts
        for alloc in allocations:
            cursor.execute(
                """INSERT INTO account (chain_id, address, balance, nonce, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (genesis_block["chain_id"], alloc["address"], alloc["balance"], alloc["nonce"], datetime.now(UTC).isoformat()),
            )

        conn.commit()
        print(f"✅ Genesis initialized in database: {db_path}")
        return True

    except sqlite3.Error as e:
        print(f"❌ Error initializing genesis in database: {e}")
        return False
    finally:
        if "conn" in locals():
            conn.close()


def register_wallet_with_service(wallet_address: str, wallet_data: dict, service_url: str = "http://localhost:8108"):
    """Register genesis wallet with wallet daemon service.

    Note: the daemon's ``POST /v1/wallets`` creates a *new* wallet — it does
    not import the supplied address/public_key. True genesis-key import is a
    keystore-file operation; this call only registers a daemon-side record.
    """
    try:
        import httpx
    except ImportError as e:
        print(f"⚠️  Could not connect to wallet service: {e}")
        return False

    try:
        response = httpx.post(
            f"{service_url}/v1/wallets",
            json={
                "wallet_name": "genesis",
                "metadata": {"address": wallet_address, "public_key": wallet_data["public_key"], "wallet_type": "genesis"},
            },
            timeout=5,
        )

        if response.status_code in (200, 201):
            print("✅ Genesis wallet registered with wallet service")
            return True
        else:
            print(f"⚠️  Failed to register with wallet service: {response.status_code}")
            return False

    except (httpx.HTTPError, KeyError, TypeError, ValueError) as e:
        print(f"⚠️  Could not connect to wallet service: {e}")
        return False


def _resolve_and_guard_paths(args) -> tuple[Path, Path, Path]:
    """Resolve output paths under the scratch root and run the reset guard.

    Every path this tool writes to or reads from (keystore, genesis.json,
    chain DB, and the node library's data dir via ``init_db``) must resolve
    under ``AITBC_RESET_SCRATCH``. With the marker set and no explicit paths,
    scratch-relative defaults apply so ``aitbc genesis init`` (which forwards
    no paths) still works. Exits 1 on refusal — a bare ``return`` reported a
    false success to the CLI wrapper.
    """
    try:
        scratch = reset_guard.scratch_root()
    except reset_guard.ResetGuardError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    db_path = Path(args.db_path or scratch / "data" / args.chain_id / "chain.db")
    keystore_path = Path(args.keystore_path or scratch / "keystore" / "genesis.json")
    genesis_path = Path(args.genesis_path or scratch / "data" / args.chain_id / "genesis.json")
    try:
        reset_guard.assert_scratch_targets(db_path, keystore_path, genesis_path)
        reset_guard.assert_data_dir_env()
        reset_guard.assert_not_live_chain(args.chain_id)
    except reset_guard.ResetGuardError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    return db_path, keystore_path, genesis_path


def main():
    parser = argparse.ArgumentParser(description="Unified Genesis Block and Wallet Generation")
    parser.add_argument("--chain-id", default="ait-mainnet", help="Chain ID")
    parser.add_argument("--proposer", help="Proposer address (defaults to genesis wallet)")
    parser.add_argument("--create-wallet", action="store_true", help="Create genesis wallet")
    parser.add_argument("--password", help="Wallet password (auto-generated if not provided)")
    parser.add_argument("--db-path", help="Database path (default: scratch data/chain.db)")
    parser.add_argument("--keystore-path", help="Keystore path (default: scratch keystore/genesis.json)")
    parser.add_argument("--genesis-path", help="Genesis config path (default: scratch data/<chain>/genesis.json)")
    parser.add_argument("--force", action="store_true", help="Force overwrite existing genesis")
    parser.add_argument("--register-service", action="store_true", help="Register with wallet service")
    parser.add_argument("--service-url", default="http://localhost:8108", help="Wallet service URL")

    args = parser.parse_args()

    db_path, keystore_path, genesis_path = _resolve_and_guard_paths(args)

    # The CLI hands the secret through the environment (AITBC_GENESIS_PASSWORD)
    # so it never sits on the subprocess argv; --password remains for direct use.
    wallet_password = args.password or os.environ.get("AITBC_GENESIS_PASSWORD")

    print(f"🌟 Unified Genesis Generation for {args.chain_id}")
    print("=" * 60)

    # Create genesis wallet
    if args.create_wallet:
        print("\n📝 Creating Genesis Wallet...")
        wallet_result = create_genesis_wallet(wallet_password, args.chain_id)

        print(f"Address: {wallet_result['address']}")
        print(f"Public key: {wallet_result['public_key']}")

        save_genesis_wallet(wallet_result["wallet"], keystore_path, wallet_result["password"])
        print(f"Wallet saved to: {keystore_path}")
        print("⚠️  IMPORTANT: The private key and password are saved to the keystore file.")
        print("⚠️  NEVER share or print the private key or password.")

        proposer = args.proposer or wallet_result["address"]
    else:
        proposer = args.proposer or "genesis"
        wallet_result = None

    # Create genesis block
    print("\n📦 Creating Genesis Block...")
    genesis_block = create_genesis_block(args.chain_id, proposer)
    print(f"Height: {genesis_block['height']}")
    print(f"Hash: {genesis_block['hash']}")
    print(f"Proposer: {genesis_block['proposer']}")

    # Create allocations
    print("\n💰 Creating Genesis Allocations...")
    if wallet_result:
        allocations = create_genesis_allocations(wallet_result["address"])
    else:
        allocations = create_genesis_allocations(proposer)

    print(f"Total allocations: {len(allocations)}")
    for alloc in allocations[:3]:  # Show first 3
        balance_ait = units_to_ait(alloc["balance"])  # Convert compute-units to AIT
        print(f"  - {alloc['address']}: {balance_ait} AIT ({alloc['balance']} compute-units)")

    # Save genesis configuration
    print("\n💾 Saving Genesis Configuration...")
    save_genesis_json(genesis_block, allocations, genesis_path)
    print(f"Genesis config saved to: {genesis_path}")

    # Initialize database
    print("\n🗄️  Initializing Database...")
    if init_db is not None:
        try:
            init_db(args.chain_id)
        # pluggable node-lib init_db may raise anything
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️  Could not initialize database schema via node: {exc}")
    if initialize_genesis_database(genesis_block, allocations, db_path):
        print(f"Database initialized: {db_path}")

    # Register with wallet service
    if args.register_service and wallet_result:
        print("\n🔗 Registering with Wallet Service...")
        register_wallet_with_service(wallet_result["address"], wallet_result["wallet"], args.service_url)

    print("\n✅ Unified Genesis Generation Complete!")
    print("\n📋 Summary:")
    print(f"  Chain ID: {args.chain_id}")
    print(f"  Genesis Block: {genesis_block['hash']}")
    if wallet_result:
        print(f"  Genesis Wallet: {wallet_result['address']}")
        print("  ⚠️  IMPORTANT: The wallet password is saved to the keystore file.")
        print("  ⚠️  NEVER share or print the password.")
    print(f"  Database: {db_path}")
    print(f"  Config: {genesis_path}")


if __name__ == "__main__":
    main()
