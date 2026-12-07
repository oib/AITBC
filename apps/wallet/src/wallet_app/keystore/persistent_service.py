"""
Persistent Keystore Service - Fixes data loss on restart
Replaces the in-memory-only keystore with database persistence
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_bytes
from typing import Any

import httpx

from ..crypto.encryption import EncryptionError, EncryptionSuite
from ..rpc_parse import require_account_nonce
from ..security import validate_password_rules, wipe_buffer
from ..spend_policy import assert_transfer_allowed
from ..settings import settings
from aitbc.aitbc_logging import get_logger
from aitbc.utils.validation import validate_address

logger = get_logger(__name__)


class WalletExistsError(ValueError):
    """Wallet id is already registered — pre-check hit or insert race."""


class PasswordPolicyError(ValueError):
    """Password failed the policy rules."""


class InvalidSecretKeyError(ValueError):
    """Caller-supplied secret key is malformed or outside the curve order."""


class NonceFloorUnknownError(RuntimeError):
    """#4427: the pending-nonce floor could not be established — the node's
    nonce view answered incomplete, or the probe failed. /send refuses
    (503) rather than sign at the sealed nonce: a same-nonce resubmit can
    evict an earlier send whose caller already saw success."""


# Expected failure surface below: chain RPC HTTP I/O (httpx), sqlite
# keystore-store errors, keystore crypto failures (EncryptionError),
# key/address decode and data-shape errors. RuntimeError covers
# abort-style raises; genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    sqlite3.Error,
    EncryptionError,
)

_ops_error_types_cache: tuple[type[BaseException], ...] | None = None


def _ops_error_types() -> tuple[type[BaseException], ...]:
    """``_OPS_ERRORS`` plus the eth_keys/eth_utils signature-failure types.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``BadSignature``/``ValidationError`` can only be raised by a
    call that already imported the eth stack (the signing paths below
    lazy-import it) — so resolving the types here keeps eth_keys/eth_utils/
    eth_hash out of this module's import graph (#3884). Import failure
    degrades to the base tuple, matching an environment without the optional
    eth deps installed.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from eth_keys.exceptions import BadSignature
            from eth_utils.exceptions import ValidationError as EthValidationError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (BadSignature, EthValidationError)
    return _ops_error_types_cache


_DEFAULT_DB = settings.ledger_db_path.parent / "keystore.db"

# #3293: per-sender nonce locks must live at module scope — get_keystore()
# builds a new service instance per request, so an instance lock serializes
# nothing. The lock covers nonce read → sign → submit: two concurrent /send
# calls from one wallet otherwise sign the same nonce, and a higher-fee
# second send evicts an already-acknowledged first from the mempool.
_SENDER_NONCE_LOCKS: dict[str, threading.Lock] = {}
_SENDER_NONCE_LOCKS_GUARD = threading.Lock()


def _sender_nonce_lock(address: str) -> threading.Lock:
    with _SENDER_NONCE_LOCKS_GUARD:
        return _SENDER_NONCE_LOCKS.setdefault(address, threading.Lock())


# #3308: wallet_access_log gets a row per unlock/sign/send — cap it so the
# audit table cannot grow without bound. Keeps the newest N rows by id.
_ACCESS_LOG_MAX_ROWS = int(os.getenv("WALLET_ACCESS_LOG_MAX_ROWS", "100000"))

# #1858: domain tag separating /sign digests from transaction digests. Must
# not start with "{" — canonical tx JSON always does, which makes the two
# digest domains disjoint.
_MESSAGE_SIGN_DOMAIN = b"aitbc.wallet.message.v1\x00"


def _validate_send_inputs(*, amount: int, fee: int, nonce: int | None, recipient: str) -> None:
    """Refuse unsignable send parameters before they reach tx_data.

    The node only accepts positive-amount transfers with fee >= 0 and a
    0x+40hex recipient; a negative amount would also underflow the node's
    ``amount + fee <= balance`` admission check. Shape-only check on the
    recipient — ``validate_address`` additionally demands the EIP-55
    checksum, which would reject lowercase-but-valid input the node accepts.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if fee < 0:
        raise ValueError("fee must not be negative")
    if nonce is not None and nonce < 0:
        raise ValueError("nonce must not be negative")
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", recipient):
        raise ValueError(f"recipient is not a valid 0x address: {recipient!r}")


@dataclass
class WalletRecord:
    """Wallet record with database persistence"""

    wallet_id: str
    public_key: str
    salt: bytes
    nonce: bytes
    ciphertext: bytes
    metadata: dict[str, str]
    created_at: str
    updated_at: str


class PersistentKeystoreService:
    """Persistent keystore with database storage and proper encryption"""

    def __init__(self, db_path: Path | None = None, encryption: EncryptionSuite | None = None) -> None:
        # SECURITY FIX: Validate path is within allowed directory to prevent directory traversal
        default_path = _DEFAULT_DB.resolve()
        if db_path is None:
            self.db_path = default_path
        else:
            self.db_path = Path(db_path).resolve()
            # Ensure the resolved path is within allowed directories. Component-
            # wise check, not string prefix: "…/aitbc-other" must not pass for
            # "/var/lib/aitbc" (#3308).
            cwd = Path.cwd().resolve()
            allowed = [
                cwd,
                cwd / "data",
                # The configured data dir (AITBC_DATA_DIR/data) — the same
                # root ledger_db_path and _DEFAULT_DB derive from. Without it
                # a non-default DATA_DIR makes every explicit db_path reject.
                settings.ledger_db_path.parent.resolve(),
                Path("/var/lib/aitbc").resolve(),
                Path("/var/lib/aitbc/data").resolve(),
            ]
            if not any(self.db_path.is_relative_to(a) for a in allowed):
                raise ValueError(f"Invalid database path: {self.db_path}. Path must be within {allowed}")

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._encryption = encryption or EncryptionSuite()
        self._lock = threading.Lock()
        self._initialized = False

    def _ensure_initialized(self) -> None:
        """Lazy initialization of database"""
        if not self._initialized:
            self._init_database()
            self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        """Open a keystore connection with the #3869 pragma recipe (#3909).

        WAL + busy_timeout=30000 + synchronous=NORMAL on every connection —
        the keystore sees concurrent readers/writers and the rollback
        journal + 5s default surfaced "database is locked" early.
        """
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_database(self) -> None:
        """Initialize database schema"""
        with self._lock:
            conn = self._connect()
            # The keystore holds encrypted private keys; sqlite creates it with the
            # process umask (commonly 0644), leaving it readable by every local user.
            # Restrict to owner-only as soon as it exists.
            try:
                os.chmod(self.db_path, 0o600)
            except OSError as exc:  # pragma: no cover - platform/filesystem dependent
                logger.warning("Could not restrict keystore permissions on %s: %s", self.db_path, exc)
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS wallets (
                        wallet_id TEXT PRIMARY KEY,
                        public_key TEXT NOT NULL,
                        salt BLOB NOT NULL,
                        nonce BLOB NOT NULL,
                        ciphertext BLOB NOT NULL,
                        metadata TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS wallet_access_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        wallet_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        success INTEGER NOT NULL,
                        ip_address TEXT,
                        FOREIGN KEY (wallet_id) REFERENCES wallets (wallet_id)
                    )
                """)

                # Indexes for performance
                conn.execute("CREATE INDEX IF NOT EXISTS idx_wallets_created_at ON wallets(created_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_access_log_wallet_id ON wallet_access_log(wallet_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_access_log_timestamp ON wallet_access_log(timestamp)")

                conn.commit()
            finally:
                conn.close()

    def list_wallets(self) -> list[str]:
        """List all wallet IDs"""
        self._ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute("SELECT wallet_id FROM wallets ORDER BY created_at DESC")
                return [row[0] for row in cursor.fetchall()]
            finally:
                conn.close()

    def list_records(self) -> Iterable[WalletRecord]:
        """List all wallet records"""
        self._ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute("""
                    SELECT wallet_id, public_key, salt, nonce, ciphertext, metadata, created_at, updated_at
                    FROM wallets
                    ORDER BY created_at DESC
                """)

                for row in cursor.fetchall():
                    metadata = json.loads(row[5])
                    yield WalletRecord(
                        wallet_id=row[0],
                        public_key=row[1],
                        salt=row[2],
                        nonce=row[3],
                        ciphertext=row[4],
                        metadata=metadata,
                        created_at=row[6],
                        updated_at=row[7],
                    )
            finally:
                conn.close()

    def _get_wallet_unlocked(self, wallet_id: str) -> WalletRecord | None:
        """Get wallet record by ID (internal method, assumes caller holds lock)"""
        conn = self._connect()
        try:
            cursor = conn.execute(
                """
                SELECT wallet_id, public_key, salt, nonce, ciphertext, metadata, created_at, updated_at
                FROM wallets
                WHERE wallet_id = ?
            """,
                (wallet_id,),
            )

            row = cursor.fetchone()
            if row:
                metadata = json.loads(row[5])
                return WalletRecord(
                    wallet_id=row[0],
                    public_key=row[1],
                    salt=row[2],
                    nonce=row[3],
                    ciphertext=row[4],
                    metadata=metadata,
                    created_at=row[6],
                    updated_at=row[7],
                )
            return None
        finally:
            conn.close()

    def get_wallet(self, wallet_id: str) -> WalletRecord | None:
        """Get wallet record by ID"""
        self._ensure_initialized()
        with self._lock:
            return self._get_wallet_unlocked(wallet_id)

    def _register_account_on_chain(self, address: str) -> dict[str, Any]:
        """Register the wallet address on the blockchain"""
        try:
            rpc_url = settings.blockchain_rpc_url
            response = httpx.post(f"{rpc_url}/rpc/register-account", json={"address": address}, timeout=10.0)
            response.raise_for_status()
            result = response.json()
            return {
                "success": result.get("success", False),
                "created": result.get("created", False),
                # The node does not create account rows outside consensus; a valid
                # address it has never seen comes back pending until its first credit.
                "pending": result.get("pending", False),
                "message": result.get("message", ""),
                "balance": result.get("balance", 0),
            }
        except _ops_error_types() as e:
            # Log but don't fail - wallet is still created locally
            return {
                "success": False,
                "created": False,
                "pending": False,
                "message": f"Failed to register on chain: {str(e)}",
                "balance": 0,
            }

    @staticmethod
    def _resolve_signing_key(secret: bytes | None) -> tuple[Any, bytes]:
        """Validate the caller secret (or mint one) and build the keypair.

        secp256k1 keys: the chain's canonical address format is EVM 0x
        and the node verifies secp256k1 keccak signatures — the Ed25519
        keys this used to mint could never produce one (#1078).
        """
        if secret is None:
            secret_bytes = token_bytes(32)
        else:
            if len(secret) != 32:
                raise InvalidSecretKeyError("secret key must be 32 bytes")
            secret_bytes = secret

        from eth_keys import keys as _eth_keys
        from eth_utils.exceptions import ValidationError as EthValidationError

        try:
            pk_obj = _eth_keys.PrivateKey(secret_bytes)
        except EthValidationError as exc:
            raise InvalidSecretKeyError("secret key is not a valid secp256k1 private key") from exc
        return pk_obj, secret_bytes

    def create_wallet(
        self,
        wallet_id: str,
        password: str,
        secret: bytes | None = None,
        metadata: dict[str, str] | None = None,
        ip_address: str | None = None,
    ) -> WalletRecord:
        """Create a new wallet with database persistence and blockchain registration"""
        self._ensure_initialized()
        with self._lock:
            # Check if wallet already exists (use unlocked version to avoid deadlock)
            if self._get_wallet_unlocked(wallet_id):
                raise WalletExistsError("wallet already exists")

            try:
                validate_password_rules(password)
            except ValueError as exc:
                raise PasswordPolicyError(str(exc)) from exc

            metadata_map = {str(k): str(v) for k, v in (metadata or {}).items()}

            pk_obj, secret_bytes = self._resolve_signing_key(secret)

            salt = token_bytes(self._encryption.salt_bytes)
            nonce = token_bytes(self._encryption.nonce_bytes)
            ciphertext = self._encryption.encrypt(password=password, plaintext=secret_bytes, salt=salt, nonce=nonce)

            # public_key carries the derived 0x chain address — what the
            # node's signature recovery compares sender against. The
            # key_scheme marker lets send refuse legacy Ed25519 rows
            # instead of producing a signature that can never verify.
            # EIP-55 checksummed: validate_address and the node's recovery
            # comparison both require it — lowercasing breaks both.
            public_key_hex = pk_obj.public_key.to_checksum_address()
            metadata_map.setdefault("key_scheme", "secp256k1")
            now = datetime.now(UTC).isoformat()

            conn = self._connect()
            try:
                try:
                    conn.execute(
                        """
                        INSERT INTO wallets (wallet_id, public_key, salt, nonce, ciphertext, metadata, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                        (wallet_id, public_key_hex, salt, nonce, ciphertext, json.dumps(metadata_map), now, now),
                    )

                    # Log creation
                    conn.execute(
                        """
                        INSERT INTO wallet_access_log (wallet_id, action, timestamp, success, ip_address)
                        VALUES (?, ?, ?, ?, ?)
                    """,
                        (wallet_id, "created", now, 1, ip_address),
                    )

                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    # Lost the pre-check race against another writer — the
                    # wallets PK is the arbiter (#3298).
                    conn.rollback()
                    raise WalletExistsError("wallet already exists") from exc
            finally:
                conn.close()

            # Register account on blockchain. The chain identity is the
            # address derived from the stored secret (public_key_hex) — a
            # caller-supplied metadata "address" can disagree with the key
            # and would register/balance an address this wallet cannot spend
            # from (#1453). metadata.address stays display-only.
            claimed_address = metadata_map.get("address")
            if claimed_address and claimed_address != public_key_hex:
                logger.warning(
                    "wallet %s: metadata address %s does not match derived address %s — registering derived",
                    wallet_id,
                    claimed_address,
                    public_key_hex,
                )
            chain_registration = self._register_account_on_chain(public_key_hex)
            if chain_registration["success"]:
                metadata_map["chain_registered"] = "true"
                metadata_map["chain_balance"] = str(chain_registration.get("balance", 0))
                if chain_registration.get("created"):
                    metadata_map["chain_status"] = "created"
                elif chain_registration.get("pending"):
                    metadata_map["chain_status"] = "unfunded"
                else:
                    metadata_map["chain_status"] = "existing"
            else:
                metadata_map["chain_registered"] = "false"
                metadata_map["chain_status"] = "pending"
                metadata_map["chain_error"] = chain_registration.get("message", "")
                # A caller-supplied balance must not survive a failed
                # registration — the node never vouched for it (#3298).
                metadata_map.pop("chain_balance", None)

            record = WalletRecord(
                wallet_id=wallet_id,
                public_key=public_key_hex,
                salt=salt,
                nonce=nonce,
                ciphertext=ciphertext,
                metadata=metadata_map,
                created_at=now,
                updated_at=now,
            )

            return record

    def unlock_wallet(self, wallet_id: str, password: str, ip_address: str | None = None) -> bytearray:
        """Unlock wallet and return the secret as a mutable buffer the caller must wipe."""
        record = self.get_wallet(wallet_id)
        if record is None:
            self._log_access(wallet_id, "unlock_failed", False, ip_address)
            raise KeyError("wallet not found")

        try:
            secret = self._encryption.decrypt(
                password=password, ciphertext=record.ciphertext, salt=record.salt, nonce=record.nonce
            )
            self._log_access(wallet_id, "unlock_success", True, ip_address)
            return secret
        except EncryptionError as exc:
            self._log_access(wallet_id, "unlock_failed", False, ip_address)
            raise ValueError("failed to decrypt wallet") from exc

    def delete_wallet(self, wallet_id: str) -> bool:
        """Delete a wallet and all its access logs"""
        # Outside the lock: _ensure_initialized -> _init_database acquires it, and
        # threading.Lock is not reentrant.
        self._ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                # Delete access logs first
                conn.execute("DELETE FROM wallet_access_log WHERE wallet_id = ?", (wallet_id,))

                # Delete wallet
                cursor = conn.execute("DELETE FROM wallets WHERE wallet_id = ?", (wallet_id,))

                conn.commit()
                return cursor.rowcount > 0
            finally:
                conn.close()

    def sign_message(self, wallet_id: str, password: str, message: bytes, ip_address: str | None = None) -> bytes:
        """Sign a message with the wallet's secp256k1 key.

        Returns the 65-byte recoverable signature over a domain-separated
        digest — ``keccak256(_MESSAGE_SIGN_DOMAIN + message)`` — so the
        output can never verify as a transaction signature. #1858: the old
        scheme signed ``keccak256(message)`` verbatim, identical to
        ``sign_and_submit_transaction``; an admin-key holder could submit
        ``message=<canonical tx JSON>`` and obtain a valid signature for
        any tx payload. The domain tag starts with a non-``{"`` byte, so
        ``tag + message`` can never equal a canonical tx JSON encoding —
        the two digest domains are disjoint by construction.
        """
        try:
            # decrypt() returns a wipeable bytearray — use it directly so the
            # live plaintext buffer is the one wipe_buffer zeroes (#1746).
            secret_bytes = self.unlock_wallet(wallet_id, password, ip_address)
            try:
                from eth_keys import keys as _eth_keys
                from eth_utils import keccak

                signing_key = _eth_keys.PrivateKey(bytes(secret_bytes))
                signature = signing_key.sign_msg_hash(keccak(_MESSAGE_SIGN_DOMAIN + message))
                self._log_access(wallet_id, "sign_success", True, ip_address)
                return signature.to_bytes()
            finally:
                wipe_buffer(secret_bytes)
        except _ops_error_types():
            self._log_access(wallet_id, "sign_failed", False, ip_address)
            raise

    def sign_and_submit_transaction(
        self,
        wallet_id: str,
        password: str,
        recipient: str,
        amount: int,
        fee: int = 1000,
        nonce: int | None = None,
        chain_id: str | None = None,
        payload: dict[str, Any] | None = None,
        ip_address: str | None = None,
    ) -> dict[str, Any]:
        """
        Sign and submit a transaction to the blockchain.

        Args:
            wallet_id: Sender wallet ID
            password: Wallet password
            recipient: Recipient address (hex)
            amount: Amount to transfer
            fee: Transaction fee (default 1000)
            nonce: Transaction nonce (auto-fetched if None)
            chain_id: Chain ID (required: explicit or the service's CHAIN_ID)
            payload: Optional transaction payload data
            ip_address: Client IP for logging

        Returns:
            Transaction result including tx_hash
        """
        # #2868: failures before _submit_transaction_to_chain are provably
        # local — nothing was broadcast — so they are definite (safe retry),
        # not 'uncertain'. Anything after the submit call may have landed.
        # #3294: the wallet lookup and spend-policy gate sit INSIDE the
        # try — an unknown wallet_id (KeyError) and a policy rejection are
        # equally provably-local; raised before the try they escaped the
        # route as HTTP 500 with a terminal 'uncertain' Idempotency-Key.
        broadcast_attempted = False
        sender_address: str | None = None
        try:
            record = self.get_wallet(wallet_id)
            if not record:
                raise KeyError(f"Wallet not found: {wallet_id}")

            sender_address = record.public_key

            assert_transfer_allowed(amount, payload)

            # Legacy Ed25519 wallets (pre-migration rows carry no
            # key_scheme) cannot produce a signature the node accepts —
            # refuse clearly rather than sign unverifiable bytes (#1078).
            if record.metadata.get("key_scheme") != "secp256k1":
                raise ValueError(
                    f"wallet {wallet_id} holds a legacy Ed25519 key and cannot sign transactions — "
                    "create a new wallet (secp256k1) and migrate funds"
                )

            # Unlock wallet to get signing key — the returned bytearray is the
            # buffer wipe_buffer zeroes; copying it would leave plaintext live.
            secret_bytes = self.unlock_wallet(wallet_id, password, ip_address)
            nonce_lock = _sender_nonce_lock(sender_address)
            nonce_lock_acquired = False
            try:
                # #3293: hold the per-sender lock across nonce read → sign →
                # submit so concurrent sends cannot sign the same slot.
                nonce_lock.acquire()
                nonce_lock_acquired = True

                from eth_keys import keys as _eth_keys

                signing_key = _eth_keys.PrivateKey(bytes(secret_bytes))

                # Ensure chain_id: explicit argument or the service's configured
                # chain — never a hard-coded default on the signing path.
                # Resolved before the nonce read: the mempool probe is
                # chain-scoped when the node supports it.
                if chain_id is None:
                    chain_id = os.getenv("CHAIN_ID")
                if not chain_id:
                    raise ValueError(
                        "chain_id is required: pass it explicitly or set CHAIN_ID "
                        "for this service; refusing to sign a transaction for a guessed chain"
                    )

                # Fetch nonce from blockchain if not provided
                nonce = self._resolve_send_nonce(sender_address, nonce, chain_id)

                # Normalize addresses — keep the EIP-55 checksum on the
                # sender: lowercasing it fails validate_address and the
                # node's recovered-address comparison (#1078).
                sender = sender_address.strip()
                recipient = recipient.strip()
                if not recipient.startswith("0x"):
                    recipient = "0x" + recipient

                # Input validation before signing: the node only accepts
                # positive-amount transfers with fee >= 0 and a 0x+40hex
                # recipient. Refuse locally instead of signing a transaction
                # the node must reject — a negative amount would also defeat
                # the sender-balance admission check (amount + fee <= balance).
                _validate_send_inputs(amount=amount, fee=fee, nonce=nonce, recipient=recipient)

                # Build transaction data — EXACTLY the fields the node signs
                # for verification (_unsigned_tx_fields): no timestamp (the
                # node never sees one, so a signed timestamp broke verify)
                tx_data = {
                    "from": sender,
                    "to": recipient,
                    "amount": amount,
                    "fee": fee,
                    "nonce": nonce,
                    "chain_id": chain_id,
                    "type": "TRANSFER",
                }

                # #2931: payload.type/payload.auth are consensus-significant
                # on the node — payload["type"] overrides this envelope's
                # TRANSFER type at resolution (state_transition_txmeta
                # _tx_type / rpc utils _resolved_tx_type) and payload["auth"]
                # carries operator-authorization material. /send is a plain
                # TRANSFER contract; refuse caller-controlled protocol
                # fields instead of signing them into the envelope.
                reserved = {"type", "auth"}.intersection(payload or {})
                if reserved:
                    raise ValueError(f"payload keys {sorted(reserved)} are reserved and cannot be set")

                # Add custom payload if provided — then pin the fields the
                # node's TransactionRequest validator injects before signature
                # verification (payload.to / payload.amount, #1669). The signed
                # bytes must equal what the node rebuilds, so the wallet sets
                # them itself with the same setdefault semantics; node-side
                # injection then becomes a no-op and the signature verifies.
                signed_payload = dict(payload) if payload else {}
                signed_payload.setdefault("to", recipient)
                signed_payload.setdefault("amount", amount)
                tx_data["payload"] = signed_payload

                # Sign keccak256 of the canonical JSON with secp256k1 —
                # the same message the node's verify_transaction_signature
                # reconstructs (#1078).
                from eth_utils import keccak

                message = json.dumps(tx_data, sort_keys=True, separators=(",", ":")).encode()
                signature_hex = signing_key.sign_msg_hash(keccak(message)).to_hex()

                # Submit to blockchain RPC
                broadcast_attempted = True
                result = self._submit_transaction_to_chain(tx_data, signature_hex)

                # Log success
                self._log_access(wallet_id, "transaction_submitted", True, ip_address)

                # The node answers {"success": true, "transaction_hash": ...}
                # — the old tx_hash key made every accepted tx read as failed
                # (#1078).
                return {
                    "success": result.get("success", False),
                    "tx_hash": result.get("transaction_hash") or result.get("tx_hash"),
                    "status": result.get("status", "pending"),
                    "sender": sender,
                    "recipient": recipient,
                    "amount": amount,
                    "fee": fee,
                    "nonce": nonce,
                    "signature": signature_hex[:32] + "...",  # Truncated for security
                    # #1859: broadcast-outcome classification — "definite"
                    # means the node refused before mempool admission (safe
                    # retry); "ambiguous" means the tx may have landed.
                    **({"definite": True} if result.get("definite") else {}),
                    **({"ambiguous": True} if result.get("ambiguous") else {}),
                }

            finally:
                wipe_buffer(secret_bytes)
                if nonce_lock_acquired:
                    nonce_lock.release()

        except NonceFloorUnknownError as e:
            self._log_access(wallet_id, "transaction_failed", False, ip_address)
            return {
                "success": False,
                "error": str(e),
                "sender": sender_address,
                "recipient": recipient if "recipient" in locals() else None,
                # Provably pre-broadcast and safe to retry once the node can
                # classify again — the route maps this flag to 503 (#4427).
                "definite": True,
                "nonce_unavailable": True,
            }
        except _ops_error_types() as e:
            self._log_access(wallet_id, "transaction_failed", False, ip_address)
            return {
                "success": False,
                "error": str(e),
                "sender": sender_address,
                "recipient": recipient if "recipient" in locals() else None,
                # #2868: pre-broadcast local failures (validation, missing
                # key scheme, nonce RPC, signing) are definite — the tx
                # provably never left the wallet. Post-submit failures stay
                # unflagged so the caller treats them as ambiguous.
                **({"definite": True} if not broadcast_attempted else {"ambiguous": True}),
            }

    def _get_account_nonce(self, address: str) -> int:
        """Fetch current nonce from blockchain for an address.

        Any lookup error previously answered nonce 0 — a silent wrong nonce
        signs a transaction the node then rejects as a nonce conflict, and on
        a replayed account it can re-sign an already-sealed one (#1078).
        Errors propagate instead — including a malformed 200 whose nonce
        field is missing, null, a string, a bool, negative or a float
        (#3044): that is no nonce source at all, never a fabricated 0.
        """
        if not validate_address(address):
            raise ValueError(f"cannot fetch nonce for invalid address {address!r}")
        rpc_url = settings.blockchain_rpc_url
        response = httpx.get(f"{rpc_url}/rpc/accounts/{address}", timeout=10.0)
        response.raise_for_status()
        data = response.json()
        return require_account_nonce(data, context=address)

    def _resolve_send_nonce(self, sender_address: str, nonce: int | None, chain_id: str) -> int:
        """Nonce for a /send: auto-floored past pending mempool entries when
        the caller gave none (#3293); a caller-supplied nonce is only
        floor-checked."""
        if nonce is None:
            return self._next_send_nonce(sender_address, chain_id)
        # #1859: a caller-supplied nonce below the confirmed account nonce
        # is a guaranteed node rejection — refuse locally instead of
        # signing a doomed transaction. Gaps and future nonces remain the
        # caller's choice.
        account_nonce = self._get_account_nonce(sender_address)
        if nonce < account_nonce:
            raise ValueError(f"nonce {nonce} is below the account nonce {account_nonce}")
        return nonce

    def _next_send_nonce(self, address: str, chain_id: str | None) -> int:
        """Auto-nonce for /send: the sealed nonce advanced past the sender's
        pending mempool entries (#3293 — the CLI's #2546/#2745 pending-floor
        model). A mempool probe failure or the node's explicit
        ``nonce_view_complete: false`` answer means the floor is unknown —
        /send refuses (503 via NonceFloorUnknownError, #4427) rather than
        sign at the sealed nonce and evict an earlier in-flight send; the
        per-sender lock still serializes in-process submits."""
        sealed = self._get_account_nonce(address)
        floor = self._pending_nonce_floor(address, sealed, chain_id)
        if floor is None:
            raise NonceFloorUnknownError(
                "cannot classify pending nonces for "
                f"{address}: mempool nonce view unavailable or incomplete; "
                "refusing to sign at the sealed nonce"
            )
        return floor

    def _pending_nonce_floor(self, address: str, sealed_nonce: int, chain_id: str | None) -> int | None:
        """Lowest signable nonce at or above ``sealed_nonce`` that no pending
        mempool transaction from ``address`` occupies. Returns None when the
        probe itself fails — distinct from a readable mempool with nothing
        pending, which returns ``sealed_nonce``."""
        try:
            query = "limit=500&nonce_view=true"
            if chain_id:
                query += f"&chain_id={chain_id}"
            # #4462: scope the nonce view to the signing sender — the node
            # judges completeness over that sender's pending set (#4446),
            # so a chain-wide backlog above the page cap can no longer
            # force nonce_view_complete=false and 503 every /send. Nodes
            # predating the parameter ignore it (global view, same as
            # before); the incomplete answer still fails closed.
            query += f"&sender={address}"
            response = httpx.get(f"{settings.blockchain_rpc_url}/rpc/mempool?{query}", timeout=5.0)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                return None
            if data.get("nonce_view_complete") is False:
                # The node's explicit "cannot classify" (pool over the
                # window, or classification failed) — an empty transactions
                # list here is NOT an empty mempool (#4427).
                return None
            transactions = data.get("transactions")
            if not isinstance(transactions, list):
                return None
            occupied: set[int] = set()
            for tx in transactions:
                if not isinstance(tx, dict):
                    continue
                tx_nonce = tx.get("nonce")
                tx_sender = str(tx.get("from") or tx.get("sender") or "")
                if type(tx_nonce) is int and tx_nonce >= 0 and tx_sender.lower() == address.lower():
                    occupied.add(tx_nonce)
            nonce = sealed_nonce
            while nonce in occupied:
                nonce += 1
            return nonce
        except _ops_error_types():
            return None

    def _submit_transaction_to_chain(self, tx_data: dict[str, Any], signature: str) -> dict[str, Any]:
        """Submit signed transaction to blockchain RPC"""
        try:
            rpc_url = settings.blockchain_rpc_url

            # Build RPC request — the node's TransactionRequest declares
            # "from"/"to"/"signature" as the ONLY names it accepts (required
            # aliases, no populate_by_name), so sender/recipient/sig were
            # rejected outright (#1078).
            request_data = {
                "from": tx_data["from"],
                "to": tx_data["to"],
                "amount": tx_data["amount"],
                "fee": tx_data["fee"],
                "nonce": tx_data["nonce"],
                "chain_id": tx_data["chain_id"],
                "signature": signature,
                "payload": tx_data.get("payload", {}),
                "type": tx_data.get("type", "TRANSFER"),
            }

            response = httpx.post(f"{rpc_url}/rpc/transaction", json=request_data, timeout=30.0)
            response.raise_for_status()
            body = response.json()
            # A 200 carrying success:false is the node explicitly refusing
            # before mempool admission — definite, safe to retry.
            if isinstance(body, dict) and body.get("success") is False:
                return {"success": False, "definite": True, "error": body.get("error") or body.get("message") or "rejected"}
            return dict(body)

        except httpx.HTTPStatusError as e:
            # #1859: a 4xx is the node refusing before mempool admission —
            # the tx provably never broadcast, so the failure is definite
            # and a retry is safe. 5xx may have crashed mid-accept: ambiguous.
            definite = 400 <= e.response.status_code < 500
            return {
                "success": False,
                "definite": definite,
                "ambiguous": not definite,
                "error": f"HTTP {e.response.status_code}: {e.response.text}",
            }
        # 1859: any post-send failure is ambiguous, never a clean rejection
        except Exception as e:  # noqa: BLE001
            # Timeout, connection reset, unreadable body — the request may
            # have been accepted before the failure. Ambiguous: the caller
            # must treat the outcome as unknown, never a clean rejection.
            return {"success": False, "ambiguous": True, "error": str(e)}

    def update_metadata(self, wallet_id: str, metadata: dict[str, str]) -> bool:
        """Update wallet metadata"""
        # Outside the lock: _ensure_initialized -> _init_database acquires it.
        self._ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                now = datetime.now(UTC).isoformat()
                metadata_json = json.dumps(metadata)

                cursor = conn.execute(
                    """
                    UPDATE wallets
                    SET metadata = ?, updated_at = ?
                    WHERE wallet_id = ?
                """,
                    (metadata_json, now, wallet_id),
                )

                conn.commit()
                return cursor.rowcount > 0
            finally:
                conn.close()

    def _log_access(self, wallet_id: str, action: str, success: bool, ip_address: str | None = None) -> None:
        """Log wallet access for audit trail"""
        with self._lock:
            conn = self._connect()
            try:
                now = datetime.now(UTC).isoformat()
                conn.execute(
                    """
                    INSERT INTO wallet_access_log (wallet_id, action, timestamp, success, ip_address)
                    VALUES (?, ?, ?, ?, ?)
                """,
                    (wallet_id, action, now, int(success), ip_address),
                )
                # Retention: id is AUTOINCREMENT/monotonic, so deleting
                # id <= max(id) - cap keeps the newest _ACCESS_LOG_MAX_ROWS
                # rows. On a small table the threshold falls below the
                # smallest id and nothing is deleted; NULL max → no-op.
                conn.execute(
                    "DELETE FROM wallet_access_log WHERE id <= (SELECT MAX(id) - ? FROM wallet_access_log)",
                    (_ACCESS_LOG_MAX_ROWS,),
                )
                conn.commit()
            except _ops_error_types():
                # Don't fail the main operation if logging fails
                logger.debug("Wallet access log write failed for %s (%s)", wallet_id, action, exc_info=True)
            finally:
                conn.close()

    def get_access_log(self, wallet_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Get access log for a wallet"""
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    SELECT action, timestamp, success, ip_address
                    FROM wallet_access_log
                    WHERE wallet_id = ?
                    ORDER BY timestamp DESC
                    LIMIT ?
                """,
                    (wallet_id, limit),
                )

                return [
                    {"action": row[0], "timestamp": row[1], "success": bool(row[2]), "ip_address": row[3]}
                    for row in cursor.fetchall()
                ]
            finally:
                conn.close()

    def get_statistics(self) -> dict[str, Any]:
        """Get keystore statistics"""
        # Outside the lock: _ensure_initialized -> _init_database acquires it.
        self._ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                # Timestamps are stored as ISO-8601 with 'T'/offset; comparing
                # them against SQLite's 'YYYY-MM-DD HH:MM:SS' datetime('now')
                # string silently miscounts. Compute the cutoff in Python so
                # both sides share one format.
                cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()

                # Wallet count
                wallet_count = conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0]

                # Recent activity
                recent_creations = conn.execute(
                    "SELECT COUNT(*) FROM wallets WHERE created_at > ?",
                    (cutoff,),
                ).fetchone()[0]

                recent_access = conn.execute(
                    "SELECT COUNT(*) FROM wallet_access_log WHERE timestamp > ?",
                    (cutoff,),
                ).fetchone()[0]

                # Access success rate
                total_access = conn.execute("SELECT COUNT(*) FROM wallet_access_log").fetchone()[0]
                successful_access = conn.execute("SELECT COUNT(*) FROM wallet_access_log WHERE success = 1").fetchone()[0]

                success_rate = (successful_access / total_access * 100) if total_access > 0 else 0

                return {
                    "total_wallets": wallet_count,
                    "created_last_24h": recent_creations,
                    "access_last_24h": recent_access,
                    "access_success_rate": round(success_rate, 2),
                    "database_path": str(self.db_path),
                }
            finally:
                conn.close()

    def backup_keystore(self, backup_path: Path) -> bool:
        """Create a backup of the keystore database"""
        # Outside the lock: _ensure_initialized -> _init_database acquires it.
        self._ensure_initialized()
        try:
            with self._lock:
                conn = self._connect()
                backup_conn = sqlite3.connect(backup_path)
                conn.backup(backup_conn)
                conn.close()
                backup_conn.close()
            # The copy carries encrypted private keys; sqlite creates it with
            # the process umask (commonly 0644). Restrict to owner-only.
            try:
                os.chmod(backup_path, 0o600)
            except OSError as exc:  # pragma: no cover - platform/filesystem dependent
                logger.warning("Could not restrict backup permissions on %s: %s", backup_path, exc)
            return True
        except _ops_error_types():
            return False

    def verify_integrity(self) -> dict[str, Any]:
        """Verify database integrity"""
        with self._lock:
            conn = self._connect()
            try:
                # Run integrity check
                result = conn.execute("PRAGMA integrity_check").fetchall()

                # Check foreign key constraints
                fk_check = conn.execute("PRAGMA foreign_key_check").fetchall()

                return {
                    "integrity_check": result,
                    "foreign_key_check": fk_check,
                    "is_valid": len(result) == 1 and result[0][0] == "ok",
                }
            finally:
                conn.close()
