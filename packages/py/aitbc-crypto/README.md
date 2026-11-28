# AITBC Crypto

Cryptographic helpers for AITBC compute-job receipts: canonical JSON
serialization, receipt hashing, and Ed25519 receipt signing and
verification (via [PyNaCl](https://pynacl.readthedocs.io/)).

## Installation

```bash
pip install aitbc-crypto
```

Requires Python 3.13.

## Quick Start

```python
from nacl.signing import SigningKey

from aitbc_crypto import ReceiptSigner, ReceiptVerifier, canonical_json, receipt_hash

receipt = {
    "version": "1",
    "receipt_id": "rcpt-001",
    "job_id": "job-123",
    "provider": "miner-1",
    "client": "client-1",
    "units": 12.5,
    "unit_type": "gpu_hour",
    "started_at": 1700000000,
    "completed_at": 1700003600,
}

# The canonical form is what gets hashed and signed.
canonical = canonical_json(receipt)
digest = receipt_hash(receipt)

# Sign and verify with Ed25519.
signing_key = SigningKey.generate()
signer = ReceiptSigner(signing_key.encode())
verifier = ReceiptVerifier(signing_key.verify_key.encode())

signature = signer.sign(receipt)
print(verifier.verify(receipt, signature))                    # True
print(verifier.verify({**receipt, "units": 99}, signature))   # False — tampered
```

## API

### `canonical_json(receipt: dict) -> str`

Serializes a receipt dict to a canonical byte-stable form: sorted keys,
compact separators, and `None` fields dropped. This exact string is what
`receipt_hash` hashes and what `ReceiptSigner`/`ReceiptVerifier` sign —
changing the serialization invalidates every receipt already issued.

### `receipt_hash(receipt: dict) -> bytes`

SHA-256 digest of `canonical_json(receipt)`.

### `Receipt`

Pydantic model for a compute-job receipt. Required fields: `version`,
`receipt_id`, `job_id`, `provider`, `client`, `units`, `unit_type`,
`started_at`, `completed_at`. Optional: `price`, `model`,
`prompt_hash`, `duration_ms`, `artifact_hash`, `coordinator_id`,
`nonce`, `chain_id`, `metadata`.

```python
from aitbc_crypto.receipt import Receipt

receipt = Receipt(
    version="1",
    receipt_id="rcpt-001",
    job_id="job-123",
    provider="miner-1",
    client="client-1",
    units=12.5,
    unit_type="gpu_hour",
    started_at=1700000000,
    completed_at=1700003600,
)
```

### `ReceiptSigner(signing_key: bytes)`

Wraps a 32-byte Ed25519 seed (e.g. `SigningKey.generate().encode()`).

```python
from nacl.signing import SigningKey

from aitbc_crypto import ReceiptSigner

signer = ReceiptSigner(SigningKey.generate().encode())
signature = signer.sign({"job_id": "job-123"})
# -> {"alg": "Ed25519",
#     "key_id": "<base64url verify key>",
#     "sig": "<base64url signature>"}
```

`key_id` lets a verifier pick the right public key from a set without
trusting the payload.

### `ReceiptVerifier(verify_key: bytes)`

Wraps a 32-byte Ed25519 public key (`signing_key.verify_key.encode()`).

```python
from nacl.signing import SigningKey

from aitbc_crypto import ReceiptSigner, ReceiptVerifier

key = SigningKey.generate()
payload = {"job_id": "job-123"}
signature = ReceiptSigner(key.encode()).sign(payload)

verifier = ReceiptVerifier(key.verify_key.encode())
ok = verifier.verify(payload, signature)   # bool — True here
```

Returns `False` for a wrong `alg`, a malformed signature, or a signature
mismatch. Unexpected internal errors are logged rather than silently
counted as a mismatch.

## Security notes

- Signatures are Ed25519 via PyNaCl's constant-time primitives.
- Signing keys are raw 32-byte seeds — this package does not provide key
  storage, encryption, or an HSM interface. Protect seeds like any other
  secret.
- The receipt hash covers exactly the canonical JSON bytes; do not
  re-serialize receipts through a different encoder before verifying.

## Development

```bash
pip install -e .
pytest
```

## Dependencies

- `pynacl>=1.5.0` — Ed25519 primitives
- `pydantic>=2.5.0` — receipt model

## License

MIT — see the repository `LICENSE` file.
