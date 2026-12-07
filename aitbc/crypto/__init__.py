"""
Cryptographic utilities for AITBC
Provides encryption, signing, hashing, and security-related functions

``transaction_service`` (the faucet/tx-signing service) is re-exported
lazily (PEP 562, #4449): ``import aitbc.crypto`` no longer pulls the tx
service's import graph for consumers that only need e.g. signature
recovery. ``from aitbc.crypto import TransactionService`` and
``aitbc.crypto.TransactionService`` keep working — the submodule is
imported on first access. The TYPE_CHECKING import keeps the re-export
fully typed for mypy.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .transaction_service import FaucetTransactionService, TransactionService

from .consensus_signing import (
    sign_block_hash,
    sign_consensus_message,
    verify_block_signature,
    verify_consensus_message,
)

# V23-05: the canonical ECDSA recovery. ``verify_signature`` is deliberately not
# re-exported from here — ``crypto.verify_signature`` already owns that name in this
# package's namespace and now delegates to this module. Import it from
# ``aitbc.crypto.signature_recovery`` directly when you want the raising variant.
from .signature_recovery import (
    SignatureMalformed,
    normalize_signature,
    recover_address,
)

# v2.0 phase A: domain-separated agent-message envelopes and registry identity
# claims (docs/agent-coordinator/agent-signed-envelopes.md).
from .agent_envelope import (
    AGENT_MSG_SIGNATURE_VERSION,
    envelope_digest,
    identity_claim,
    recover_agent_envelope_signer,
    rotation_claim,
    sign_agent_envelope,
    sign_identity_claim,
    sign_rotation_claim,
    verify_agent_envelope,
    verify_identity_claim,
    verify_rotation_claim,
)
from .crypto import (
    decrypt_private_key,
    derive_ethereum_address,
    encrypt_private_key,
    generate_ethereum_private_key,
    generate_secure_random_bytes,
    keccak256_hash,
    recover_signer,
    sha256_hash,
    sign_transaction_hash,
    validate_ethereum_address,
    verify_signature,
)
from .errors import CryptoError
from .hashing import generate_hmac, verify_hmac
from .key_recovery import (
    KeyEscrow,
    KeyEscrowStatus,
    RecoveryShare,
    escrow_key,
    recover_key,
    verify_escrow_integrity,
)
from .payment_escrow import EscrowEntry, EscrowStatus, EscrowStore, PaymentEscrow
from .secrets import (
    SecretManager,
    generate_nonce,
    generate_secure_random_int,
    generate_secure_random_string,
    get_secret_manager,
)
from .tenant_keys import (
    TenantKey,
    TenantKeyManager,
    TenantKeyPolicy,
    TenantKeyStatus,
)
from .tokens import (
    SessionManager,
    generate_api_key,
    generate_token,
    validate_api_key,
    validate_token_format,
)

# name -> submodule that defines it
_LAZY_EXPORTS = {
    "FaucetTransactionService": "transaction_service",
    "TransactionService": "transaction_service",
}

__all__ = [
    # Canonical signature recovery (V23-01..05)
    "SignatureMalformed",
    "normalize_signature",
    "recover_address",
    # Agent signed envelopes / registry identity (v2.0 phase A)
    "AGENT_MSG_SIGNATURE_VERSION",
    "envelope_digest",
    "identity_claim",
    "recover_agent_envelope_signer",
    "rotation_claim",
    "sign_agent_envelope",
    "sign_identity_claim",
    "sign_rotation_claim",
    "verify_agent_envelope",
    "verify_identity_claim",
    "verify_rotation_claim",
    # Secret management
    "SecretManager",
    "SessionManager",
    # Transaction service
    "FaucetTransactionService",
    "TransactionService",
    # Consensus signing (v0.7.5)
    "sign_block_hash",
    "sign_consensus_message",
    "verify_block_signature",
    "verify_consensus_message",
    # Payment escrow (v0.6.5)
    "EscrowEntry",
    "EscrowStatus",
    "EscrowStore",
    "PaymentEscrow",
    "decrypt_private_key",
    # Crypto errors
    "CryptoError",
    # Crypto functions
    "derive_ethereum_address",
    "encrypt_private_key",
    "generate_api_key",
    "generate_ethereum_private_key",
    # Hashing functions
    "generate_hmac",
    "generate_nonce",
    "generate_secure_random_bytes",
    "generate_secure_random_int",
    "generate_secure_random_string",
    # Key recovery (v0.15.1)
    "KeyEscrow",
    "KeyEscrowStatus",
    "RecoveryShare",
    "escrow_key",
    "recover_key",
    "verify_escrow_integrity",
    # Token functions
    "generate_token",
    "get_secret_manager",
    "keccak256_hash",
    "recover_signer",
    "sha256_hash",
    "sign_transaction_hash",
    "validate_api_key",
    "validate_ethereum_address",
    "validate_token_format",
    "verify_hmac",
    "verify_signature",
    # Tenant keys (v0.15.1)
    "TenantKey",
    "TenantKeyManager",
    "TenantKeyPolicy",
    "TenantKeyStatus",
]


def __getattr__(name: str):
    """PEP 562 lazy resolution for re-exports and submodules."""
    import importlib

    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        value = getattr(importlib.import_module(f"{__name__}.{target}"), name)
        globals()[name] = value
        return value
    # Preserve ``aitbc.crypto.<submodule>`` attribute access for leaf
    # modules (signature_recovery, url helpers, ...) that were reachable
    # once their submodule had been imported anywhere.
    try:
        return importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.{name}":
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
        raise


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
