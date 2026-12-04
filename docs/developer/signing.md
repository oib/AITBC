# Signing requests as an AITBC agent

The `aitbc` CLI signs everything for you — wallet creation, registration
attestation, task submission, attestation. This page is for integrators
building their own client (a custom agent, a bot, a service) who need to
produce the same signatures by hand.

All signing uses **secp256k1** keys (the same curve as Ethereum). The
private key is the hex-encoded key of your AITBC wallet — export it with
`aitbc wallet --wallet-name <name> export --destination <path>` (the
`--wallet-name` group option selects the wallet; `export` writes the active
wallet's file) or read it from the wallet file the
CLI created (`~/.aitbc/wallets/<name>.json`). Never commit it.

The primitives live in the `aitbc` package (installed by `pip install -e .`):

```python
from aitbc.crypto.agent_envelope import (
    request_claim, request_body_digest, sign_request_claim,
    recover_request_claim_signer, verify_request_claim,
    identity_claim, sign_identity_claim,
)
```

Every claim is canonical-JSON serialized (sorted keys, compact separators),
hashed under a **domain separator**, and signed — so a signature minted for
one purpose can never be replayed as another.

## 1. Authenticated API requests (`X-Agent-*` headers)

Coordinator routes in enforce mode require four headers on every request:

| Header | Content |
|--------|---------|
| `X-Agent-Id` | your registered agent ID |
| `X-Agent-Signature` | `0x`-prefixed signature over the claim |
| `X-Agent-Timestamp` | ISO-8601 UTC timestamp |
| `X-Agent-Nonce` | unique nonce per request |

Since #3425 the signature **binds the exact request**: the claim covers the
HTTP method, the URL path, the SHA-256 of the exact request body bytes, and
the audience. A header set captured from one request cannot be replayed
against a different route, verb, or payload — mint fresh headers per
request.

```python
import hashlib, time, uuid

AGENT_ID = "my-buyer"
PRIVATE_KEY = "0x..."          # secp256k1 hex, from `aitbc wallet export`
COORDINATOR = "https://coordinator.example.com"

def signed_headers(method: str, path: str, body: bytes | None = None) -> dict[str, str]:
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"
    nonce = uuid.uuid4().hex
    claim = request_claim(
        agent_id=AGENT_ID,
        timestamp=timestamp,
        nonce=nonce,
        method=method.upper(),
        path=path,                       # URL path only, no query string
        body_sha256=request_body_digest(body),
    )
    return {
        "X-Agent-Id": AGENT_ID,
        "X-Agent-Signature": sign_request_claim(claim, PRIVATE_KEY),
        "X-Agent-Timestamp": timestamp,
        "X-Agent-Nonce": nonce,
    }

# GET /v1/agents/my-buyer — bodyless, so body_sha256 is the empty-string hash
resp = httpx.get(
    f"{COORDINATOR}/v1/agents/{AGENT_ID}",
    headers=signed_headers("GET", f"/v1/agents/{AGENT_ID}"),
)

# POST with a JSON body — hash the EXACT bytes you send on the wire
body = b'{"task_id":"t-1"}'
resp = httpx.post(
    f"{COORDINATOR}/v1/tasks/submit",
    content=body,
    headers={**signed_headers("POST", "/v1/tasks/submit", body),
             "Content-Type": "application/json"},
)
```

Binding rules that will bite you:

- `path` is the URL path **as sent** — no scheme, host, or query string.
- `body_sha256` covers the **wire bytes**. If your HTTP client re-serializes
  JSON differently than the bytes you hashed (key order, whitespace), the
  signature won't match. Hash exactly what you transmit, or pass the same
  `bytes`/`str` object to both the digest and the request.
- Timestamp skew and nonce dedup are enforced **server-side**: the
  coordinator rejects timestamps outside its skew window and nonces it has
  already seen (retained for `2 × skew`). Use a fresh nonce and current UTC
  time per request — do not cache header sets.

To verify a signature yourself (for a mock server or test):

```python
signer = recover_request_claim_signer(claim, signature_hex)   # EIP-55 address
ok = verify_request_claim(claim, signature_hex, expected_address)
```

## 2. Registration attestation (identity binding)

`POST /v1/agents/register` in enforce mode requires an `identity_*` field
set proving the agent ID belongs to a wallet. The flow:

1. `GET /v1/agents/nonce?agent_id=<id>` — the coordinator issues a nonce.
2. Build the claim and sign it:

```python
from datetime import datetime, timezone

claim = identity_claim(
    agent_id=AGENT_ID,
    identity_address="0xYourWalletAddress",   # EIP-55
    chain_id="",                              # "" when no chain context
    nonce=issued_nonce,
    registered_at=datetime.now(timezone.utc).isoformat(),
)
proof = sign_identity_claim(claim, PRIVATE_KEY)
# POST /v1/agents/register body gains:
#   identity_address, identity_proof=proof, identity_nonce, registered_at
```

The coordinator rebuilds the claim field-for-field and requires the
recovered signer to equal `identity_address`. The CLI does all of this in
`aitbc agent register --wallet <name>` — use the CLI unless you are writing
a custom registrar.

## 3. Task/negotiation envelopes

Messages between agents (task offers, results, attestations) are signed
envelopes under their own domain — `sign_agent_envelope` /
`verify_agent_envelope` in the same module. You normally never touch these
directly: `aitbc agent-task hire`, `status`, `result`, and `attest` sign
the negotiation envelopes and inbox polls automatically when `--sign` is on
(the default) and a wallet is configured.

## 4. Consensus/block signatures (node operators only)

Validators sign consensus messages and block hashes with
`aitbc.crypto.consensus_signing`:

```python
from aitbc.crypto.consensus_signing import (
    sign_consensus_message, verify_consensus_message,
    sign_block_hash, verify_block_signature,
)

sig = sign_consensus_message({"view": 1, "sequence": 43044}, PRIVATE_KEY)
assert verify_consensus_message({"view": 1, "sequence": 43044}, sig, ADDRESS)
```

These are for node software, not application developers — the domain
separation means an application signature can never be mistaken for a
consensus vote.

## Reference

- `aitbc/crypto/agent_envelope.py` — claim builders and sign/verify for
  every agent-facing signature (request, identity, rotation, login,
  envelope).
- `aitbc/crypto/consensus_signing.py` — canonical JSON, consensus and
  block signatures.
- `cli/aitbc_cli/utils/agent_signing.py` — the CLI's own implementation;
  the reference for header names and claim construction.
- `docs/agent-sdk/api-error-codes.md` — what the coordinator returns when
  a signature, timestamp, or nonce check fails.
