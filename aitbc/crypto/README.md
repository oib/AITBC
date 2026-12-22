# aitbc.crypto

Signing, hashing, address derivation, tokens, HMAC, escrow, consensus message
signing, and agent envelope helpers for the monorepo root `aitbc` package. Wallet
services, the blockchain node, agent-coordinator, and CLI import this tree for
Ethereum-style cryptography and request-attestation patterns.

Security architecture context:
[Security architecture](../../docs/security/2_security-architecture.md).

## Status

**root package module** — distinct from the smaller
[`packages/py/aitbc-crypto`](../../packages/py/aitbc-crypto/README.md) package listed
under [packages/](../../packages/README.md); fleet Python code typically imports
`aitbc.crypto` from the root install.

## Description

`aitbc.crypto` is a package of focused submodules re-exported through `__init__.py`:

| Area | Module(s) | Notes |
|------|-----------|--------|
| Core ECDSA / addresses | `crypto.py` | `derive_ethereum_address`, `sign_transaction_hash`, `keccak256_hash`, key encrypt/decrypt |
| Canonical recovery | `signature_recovery.py` | `recover_address`, `normalize_signature` (preferred recovery API) |
| Consensus | `consensus_signing.py` | PBFT/consensus message and block-hash signing |
| Agent envelopes | `agent_envelope.py` | Domain-separated agent message signing ([signed envelopes doc](../../docs/agent-coordinator/agent-signed-envelopes.md)) |
| Tokens & API keys | `tokens.py` | `generate_token`, `validate_token_format`, `SessionManager` |
| HMAC | `hashing.py` | `generate_hmac`, `verify_hmac` |
| Secrets / nonces | `secrets.py` | `SecretManager`, secure random helpers |
| Escrow | `payment_escrow.py` | `PaymentEscrow`, `EscrowStore` |
| Tenant keys | `tenant_keys.py` | Multi-tenant key metadata and policy |
| Key recovery | `key_recovery.py` | Escrow shares for recovery workflows |
| Transaction service | `transaction_service.py` | **Lazy-loaded** (`TransactionService`, `FaucetTransactionService`) so `import aitbc.crypto` does not pull the full tx-signing graph |

`TransactionService` and submodule attributes use PEP 562 lazy resolution in
`__init__.py` — `from aitbc.crypto import TransactionService` still works.

There is no `aitbc.crypto.security` submodule; token and HMAC helpers live in
`tokens.py` and `hashing.py` respectively.

## Stack placement

```
apps/*, cli/*, node  →  aitbc.crypto  →  eth-account / cryptography primitives
```

Consensus validators also use `consensus_signing` alongside node-local keys. Agent
coordinator identity flows use `agent_envelope` with registry claims documented in
the agent-coordinator tree.

## Development

Run tests and mypy with `/opt/aitbc/venv/bin/python` and repo root on `PYTHONPATH`.
For signature-recovery behavior, see
`tests/security/test_signature_recovery_is_canonical.py` (single canonical
implementation).

## Usage

```python
from aitbc.crypto import derive_ethereum_address, verify_signature, generate_token
from aitbc.crypto.signature_recovery import recover_address

addr = derive_ethereum_address(private_key_bytes)
```

Lazy transaction service:

```python
from aitbc.crypto import TransactionService  # imports transaction_service on first access
```

## Related documentation

- [Component READMEs (aitbc/)](../../docs/README.md#component-readmes)
- [Governance contracts (EVM reference)](../../contracts/governance/README.md) —
  separate Foundry project; not this Python module
- [packages/py/aitbc-crypto](../../packages/py/aitbc-crypto/README.md)

---
*Last updated: 2026-12-22*
