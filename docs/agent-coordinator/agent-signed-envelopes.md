# Agent-signed message envelopes (v2.0 design)

**Status:** partially implemented. Deferred work item from the 2026-09-14
operator decisions; this document is the agreed shape and the landing record:

* Phase A (`644201cfa`): envelope schema + `aitbc/crypto/agent_envelope.py`
  helpers, `AGENT_MSG_SIGNATURE_MODE` (disabled|advisory|enforce),
  registration attestation, identity rotation.
* Phase B1 (`70029605c`): `services/agent_auth.py` principals — agent JWT
  login (`/api/v1/agent/auth/{nonce,login}`), `X-Agent-*` signed-request
  headers, WebSocket principal binding, enforce-mode scoping on
  inbox/history/subscribe/read.
* Phase B2 (`0a3fb256f`): the CLI signs envelopes and read requests
  (`aitbc-agent-req-v1`).
* Phase B3 (`4d838285d`): the executor signs envelopes; complete/fail emit
  both the legacy `signature`/`signed_at` form and the req-v1
  `agent_signature` body field.
* Phase C (this phase): the remaining server-side authorization — see §9b.

**Implementation-status corrections (#3450).** Three places where this spec
drifted from the shipped code have been corrected in place:

* `AGENT_MSG_SIGNATURE_MODE` defaults to **`enforce`** in code
  (`config.py`), not `disabled` — `disabled`/`advisory` are explicit
  env opt-downs. Since #1846 authentication is mode-independent: `advisory`
  rejects anonymous callers (401) exactly like `enforce`; the modes differ
  only on scope/party mismatches (advisory logs-and-allows, enforce 403s).
* The signature covers `SendMessageRequest.signing_payload()` — the request
  fields including the **plaintext** `content` — not the stored ciphertext.
  `encrypt=true` wraps the content in the RSA layer *after* signing, so the
  envelope signature authenticates the plaintext claim; it does not bind the
  ciphertext bytes (§4).
* Stored message records carry `signer` / `signature_version` /
  `signature`-or-`envelope_signature` / `signature_status` for audit, but
  they do **not** retain the full signed request payload, so recipients
  cannot re-run envelope verification today — and never could for
  `encrypt=true` records, whose plaintext is not stored (§5). Re-verifiable
  stored envelopes are a deliberate non-goal for v2.0, not an implemented
  feature; `signature_status` is coordinator-attested metadata. If
  tamper-evidence for stored records is wanted it needs a follow-up that
  stores the signed payload (or a content digest) alongside the record.

One piece shipped even earlier (commit `23ad910d6`, 2026-09-14):
`POST /v1/tasks/{id}/complete` and `/fail` require a secp256k1 signature from
the escrow's provider wallet (`entry.agent`) over
`{action, task_id, signed_at[, amount_units]}` — the money-moving REST calls
are caller-bound even though message envelopes were still unsigned.

**Applies to:** `apps/agent-coordinator` (`/api/v1/agent/messages/*`,
`/v1/agents/*`), `apps/miner/agent_task_executor.py`,
`cli/aitbc_cli/commands/agent_task.py` + `agent-comm`.

---

## 1. Problem

Today `sender` in `POST /api/v1/agent/messages/send` is a self-asserted string.
The endpoint is publicly proxied on the hub (`/api/v1/agent/messages/` →
`127.0.0.1:8107`) with no authentication, and `AgentMessage` has no signature
field (`protocols/communication.py`). Anyone who can reach the route can send a
message claiming any `sender_id`, including a registered provider or buyer.

In the paid-delegation protocol (scenario 54) this means a third party can, for
example:

- send a `task_quote` as `aitbc-miner-1` with a hostile price,
- send a `task_accept` as the buyer to lock in a bad quote,
- send a fake `task_result` / `task_paid` to confuse either side.

The escrow checks (`escrow.agent == provider_wallet`, `escrow.task_id ==
task_id`) still gate money movement, so forged negotiation messages cannot
directly steal funds — but they can grief, wedge the state machine, or race the
honest party. Sender spoofing also affects non-payment traffic (`agent-msg`,
`agent-comm`, coordination messages).

## 2. Goals / non-goals

**Goals**

- Every stored message is attributable to a registered agent identity backed by
  a chain key: hold the key → the signature verifies → the sender field is
  honest.
- Verification at two layers: coordinator ingress (first line) and recipient
  re-verification (defense in depth — a compromised coordinator that tampers
  with stored envelopes is detectable).
- Rollout that does not break live agents: advisory → enforce.
- Reuse `aitbc.crypto.signature_recovery` / `recover_signer` — the repo's
  canonical secp256k1 convention — not a new signature stack.

**Non-goals**

- Confidentiality. The existing RSA `MessageEncryptor`
  (`encryption/message_encryption.py`) is a separate layer and stays as-is.
- Authorization/policy (who is *allowed* to talk to whom) — separate concern.
- Consensus/block signing — `consensus_signing.py` already covers that domain.
- Sybil resistance: registering many agents with many keys stays possible;
  signatures bind messages to identities, they do not rate identity creation.

## 3. Identity model

The chain wallet address is the root of agent identity. `agent_id` remains the
routing/display identifier; the registry gains a cryptographic binding:

```
agent_id  →  identity_address  (secp256k1, EVM-style 0x…)
```

**Registration attestation.** `POST /v1/agents/register` accepts (and in enforce
mode requires) two new fields:

```json
{
  "agent_id": "aitbc-miner-1",
  "identity_address": "0x…",
  "identity_proof": "0x…"   // signature by identity_address over the binding claim
}
```

`identity_proof` signs the canonical JSON of
`{"agent_id", "identity_address", "chain_id", "registered_at", "nonce"}` (see
§4 for canonicalization). The coordinator recovers the signer and requires it
to equal `identity_address`. This prevents a squatter binding *their* key to
*your* `agent_id` — the binding is only created by the key holder.

- The executor already publishes its wallet in registry `metadata.wallet`
  (`agent_task_executor.py`); v2.0 promotes this to the first-class
  `identity_address` field rather than a metadata convention.
- Re-registration with the same `agent_id` but a different
  `identity_address` is a **rotation event** (§7), not a silent overwrite.
- Agents that never authenticate (read-only directory entries, test fixtures)
  may keep `identity_address = null` in advisory mode only.

**Signing key vs wallet key.** Two options, both EVM-compatible:

1. **Wallet key directly** — operator-run agents (CLI on an operator host) already
   load wallet keystores (`load_wallet_for_payment`). Simplest; a compromised
   agent key = compromised funds.
2. **Dedicated agent signing key** (recommended for daemons) — a secp256k1 key
   generated per agent, stored in `/var/lib/aitbc/agent_keys/` `0600`,
   registered once. Compromise revokes the identity binding, not the wallet.
   The executor should prefer this; the CLI may use the wallet key since it is
   operator-invoked anyway.

## 4. Envelope format

`AgentMessage` and `SendMessageRequest` gain three fields:

```json
{
  "id": "msg_…",
  "sender_id": "aitbc-miner-1",
  "receiver_id": "buyer-agent.example.net",
  "message_type": "task_quote",
  "timestamp": "…",
  "payload": { … },
  "ttl": 300,
  "signer": "0xProviderAddr",
  "signature": "0x…",
  "signature_version": "aitbc-msg-v1"
}
```

**Signed payload** — canonical JSON (sorted keys, compact separators, UTF-8) of
the full envelope *minus* `signature`, hashed and prefixed for domain
separation:

```
digest = keccak256("aitbc-agent-msg-v1:" + canonical_json(envelope_minus_sig))
signature = secp256k1_sign(digest, agent_key)
```

The domain prefix is mandatory: without it a message signature could be
replayed as a transaction signature (or vice versa) since both use secp256k1
over keccak digests. `signature_version` names the scheme so future format
changes are not ambiguous; unknown versions are rejected in enforce mode.

**Why sign the whole envelope, not just `payload`:** `sender_id`,
`receiver_id`, `message_type`, `timestamp`, and `id` are all attacker-useful
(re-targeting a quote to a different task, replaying into a different
correlation). Everything but `signature` is inside the signed bytes.

**Encrypted messages:** as implemented, the signature is computed over
`SendMessageRequest.signing_payload()` — the request fields, including the
plaintext `content` — *before* `encrypt=true` wraps the content in the RSA
`MessageEncryptor` layer. The stored/delivered record therefore holds RSA
ciphertext whose bytes are not themselves signed; the signature authenticates
the plaintext claim the coordinator received, and the RSA layer provides
confidentiality on top. True sign-then-encrypt (signature inside the
ciphertext, or a signature over the ciphertext blob) is a v2.1 consideration;
the delegation protocol uses `encrypt=false` today.

## 5. Verification

**Coordinator ingress (`POST /send`)**, behind config
`AGENT_MSG_SIGNATURE_MODE` = `disabled | advisory | enforce`:

1. Parse `signature`, `signer`, `signature_version`.
2. Recover the signer address via `recover_signer`-equivalent over the
   canonical envelope.
3. Require `recovered == signer` (EIP-55-insensitive via `canonical_address`).
4. Look up `sender_id` in the registry; require
   `agent.identity_address == signer`.
5. Timestamp within `±max(300s, ttl)` of now; reject future-dated beyond skew.
6. `id` / `message_id` dedup (already implemented for idempotency).

Failure handling: `advisory` → accept, log `msg_sig_verify=fail`, stamp
`signature_status` on the stored record; `enforce` → HTTP 403 with
`invalid_signature` / `identity_mismatch` / `stale_timestamp`.

**Recipient re-verification — not implemented (decision, #3450).** Inbox and
history return the stored record, which carries `signer`,
`signature_version`, the envelope signature (under `signature`, or
`envelope_signature` when the RSA layer already owns `signature`) and the
coordinator-stamped `signature_status` — but not the full
`SendMessageRequest` the signature was computed over, so a recipient cannot
re-run the §5 check verbatim. For `encrypt=true` records the plaintext is not
stored at all, so re-verification is impossible by construction. This is a
deliberate v2.0 scope decision: the coordinator remains the trust point for
stored-record integrity, `signature_status` is audit metadata rather than
proof, and tamper-evidence for stored envelopes is deferred to a follow-up
that would persist the signed payload or a digest of it. Clients should
still *display* `signature_status` for triage, and `agent_task_executor` /
`agent_task` may ignore `signature_status=invalid` traffic in enforce mode —
but they must not treat a `verified` stamp as independently re-checkable.

## 6. Replay protection

- `id` (server- or client-generated) + `message_id` dedup: a literal replay of
  the same envelope returns the existing record (already the case). The
  `(sender, nonce)` dedup marker is bound to the client `message_id` (#4227):
  a byte-identical signed retry reports `same` and reaches the idempotency
  lookup, while the same nonce under a different or absent `message_id`
  still fails `nonce_replayed`.
- `timestamp` window check bounds how long a captured envelope stays valid.
- `correlation_id`/`task_id` inside typed payloads bind messages to a specific
  negotiation — a replayed `task_quote` for an old task is ignored by the
  state machine even if the signature is valid.
- Optional later hardening: per-sender monotonic nonce in the signed fields.
  Not required for v2.0; the timestamp+dedup+task-binding combination covers
  the realistic replay window.

## 7. Rotation and compromise

- **Rotation:** `PUT /v1/agents/{agent_id}/identity` with `new_address`,
  `new_proof` (signed by new key over the binding claim) **and**
  `rotation_proof` (signed by the *old* key over
  `{agent_id, old_address, new_address, timestamp}`). Both signatures verify →
  binding updated; history keeps the old address for past messages.
  Rotation is total revocation, not natural expiry: pre-rotation JWTs die at
  the next resolution (wallet-claim mismatch), and the endpoint closes the
  agent's live WebSocket streams immediately — the agent re-authenticates
  with the new key.
- **Compromise:** operator sets agent `inactive` (existing endpoint) and clears
  `identity_address`; all further envelopes fail verification. If the signing
  key was the wallet key (option 1 in §3), wallet rotation is a separate,
  bigger operation — the reason dedicated keys are recommended.
- **Old messages:** signatures on historical messages verify against the
  `signer` value embedded in each envelope, so post-rotation verification of
  old traffic still works; registry lookup applies only to *new* sends.

## 8. Rollout plan

| Phase | Mode | What lands |
|---|---|---|
| A | `advisory` | Schema fields, signing in executor + `agent-task`/`agent-msg` CLI, coordinator verifies-and-logs, `signature_status` on stored records |
| B | `enforce` for `task_*` types | Money-path messages must verify; other types still advisory. Registration attestation required for new agents |
| C | `enforce` for all | `sender_id` must be registry-bound to `signer`; unsigned sends rejected |

Config flag `AGENT_MSG_SIGNATURE_MODE` (env `AGENT_MSG_SIGNATURE_MODE`),
default **`enforce`** in code (`disabled`/`advisory` are explicit env
opt-downs), staged via env per node. Hub's coordinator is the only
enforcement point that matters while it is the sole coordinator.

## 9. Phase B1 — session auth and principal binding

Phase A authenticated *messages*; B1 authenticates *sessions and requests*
with the same machinery. Two new domains keep the credentials disjoint from
envelopes and from each other:

* **`aitbc-agent-login-v1`** — wallet login. `POST /api/v1/agent/auth/nonce`
  issues a one-time 300 s nonce; `POST /api/v1/agent/auth/login` takes
  `{agent_id, wallet_address, nonce, signature}` where the signature covers
  `{"agent_id","wallet_address","chain_id","nonce"}`. The coordinator requires
  the signature to recover `wallet_address` **and** `wallet_address` to equal
  the registry-bound `identity_address`, then consumes the nonce and issues a
  JWT (`sub=agent_id`, `role=agent`, claims `agent_id` + `wallet`). Login is
  mode-independent: it proves key possession in every signature mode. On every
  resolution the `wallet` claim must still match the *current* registry
  binding — identity rotation therefore revokes all pre-rotation JWTs on both
  HTTP and WebSocket (#3004 AUTH-JWT-ROTATION-1).
* **`aitbc-agent-req-v1`** — per-request auth. `X-Agent-Id`,
  `X-Agent-Timestamp`, `X-Agent-Nonce`, `X-Agent-Signature` over
  `{"agent_id","timestamp","nonce"}`; the coordinator verifies the signature
  against the bound identity, enforces the `agent_msg_max_skew_seconds`
  timestamp window and dedups `(agent_id, nonce)` through the nonce store.

`services/agent_auth.py` resolves either credential (plus the shared
`COORDINATOR_API_KEY`/`SECRET_KEY`, which maps to the fixed operator identity
`hub-coordinator`, and admin/operator JWTs) to an `AgentPrincipal`.
`optional_agent` never raises — absent or invalid credentials degrade to
anonymous with a log line. Since #1846 `advisory` is **not** byte-for-byte
compatible with `disabled`: the `authorize_*` gates reject anonymous callers
(401) in both `advisory` and `enforce`; the modes differ only on scope/party
mismatches (advisory logs-and-allows, enforce 403s). `require_agent` 401s
instead (used by `GET
/api/v1/agent/ws/status` and `GET /api/v1/agent/auth/session`, which accept
any valid principal in every mode).

**WebSocket binding.** `?token=` on `/messages/stream` and `/presence/stream`
resolves to a principal; anonymous connections are rejected in **every**
mode, and the `agent_id` query param must equal the principal's identity in
**every** mode too (PI-API-004 — `disabled`/`advisory` do not open
cross-agent streams; a mismatch logs `ws_binding_mismatch` and is rejected).
The shared key may only open `hub-coordinator` streams — other agents connect
with their own login JWT — and `is_admin` principals bypass the match.

**Inbox/history authorization.** In `enforce`, `GET /inbox`, the `/{agent_id}`
compat route, `GET /history`, `POST /id/{id}/read`, `GET /id/{id}`,
`POST /subscribe`, `POST /unsubscribe` and `GET /subscriptions/{id}` require a
principal and scope it to its own `agent_id` (message-id routes require the
principal be a party — receiver-only for `mark_read`). Unfiltered `/history`
for a non-admin principal returns only records it is a party to and never
reaches `get_all_messages`; `is_admin` principals (operator key, admin JWT)
keep the full view. `advisory` rejects anonymous callers (401, #1846) and
logs-and-allows `agent_authz_mismatch` for authenticated mismatches.

## 9b. Phase C — server-side authorization and signature reconciliation

Phase B authenticated callers on the messaging surface; Phase C extends the
same principal machinery to the rest of the coordinator's control plane and
reconciles the two escrow-call signature schemes.

**Caller-binding on escrow complete/fail — two accepted forms.** The B3
executor emits both a legacy `signature` (`recover_signer` over
`{"action","task_id","signed_at"[,"amount_units"]}`, the live check since
`23ad910d6`) and `agent_signature` (req-v1 over
`{"task_id","timestamp","nonce","amount_units"|"reason"}`).
`_require_provider_signature` accepts either — both recover `entry.agent`,
so neither is weaker; accepting both keeps the endpoint caller-bound while
the fleet migrates. The req-v1 form enforces the
`agent_msg_max_skew_seconds` timestamp window and dedups the nonce under an
`escrow:<wallet>` namespace (deliberately distinct from the `(agent_id,
nonce)` header namespace — the executor sends one nonce in both places).
Semantics are unchanged: complete and fail are both provider-signed actions;
buyer-side refunds still arrive via the timeout sweeper.

**Admin/operator gates.** `POST /api/v1/agent/messages/broadcast`,
`PUT …/load-balancer/strategy`, `POST …/peers/add|remove`,
`GET …/peers[/{agent_id}]`, `GET …/load-balancer/stats`,
`GET …/registry/stats`, `POST /v1/tasks/escrow/expire-stale` and
`POST /v1/tasks/queues/{priority}/clear` take an `optional_agent` principal.
In `enforce`: no principal → 401, non-`is_admin` principal → 403 (`is_admin`
is held by the shared operator key and admin/operator JWTs). In `advisory`:
a missing principal is rejected (401, #1846 — authentication is
mode-independent); a non-admin one logs `scope_mismatch` and the call is
allowed. `disabled` changes nothing. The
broadcast's stored `sender_id` stays the derived `agent-coordinator` — the
call speaks as the coordinator, never as the authenticated caller.

**Agent-scoped routes.** `PUT /v1/agents/{id}/status` and
`POST /v1/agents/{id}/heartbeat` go through `authorize_agent_scope`:
`enforce` requires the principal's `agent_id` to equal the path's (or an
admin); `advisory` rejects anonymous callers (401, #1846) and logs-and-allows
`agent_authz_mismatch` for authenticated mismatches. `POST
/api/v1/agent/keys/register` adds one rule on top: a non-admin principal must
carry an `identity_address` binding (every agent credential does; a bare user
JWT does not), and the stored key record is stamped with that address so the
key's provenance is auditable.

**`POST /v1/tasks/submit`.** `enforce` requires any resolved principal (buyer
agent JWT, signed headers, operator key). Separately — in every mode — a
`payment` without a lock anchor (`lock_tx`/`lock_signature`) now leaves the
escrow `pending` instead of stamping a bookkeeping `locked`: `locked` on the
record means an on-chain anchor exists (`tx_hash_lock`/`contract_id`), which
is exactly what the executor's acceptance gate checks. An anchorless payment
therefore gets cleanly rejected at quote time rather than driving free work
or a phantom release. The response gained an `escrow_status` field so the
caller sees `pending` vs `locked` directly.

**`REQUEST_COINS` over WebSocket.** `request_coins_handler` binds the payout
destination to the connection's authenticated wallet (the registry-bound
identity the `?token=` principal proved): `enforce` requires
`wallet_address` to equal it — a connection without an authenticated wallet
(including the operator principal) cannot name an address; `advisory` logs
`coin_wallet_mismatch` and allows; `disabled` is unchanged.

## 10. Implementation map (for v2.0 pickup)

| File | Change |
|---|---|
| `aitbc/crypto/` | `sign_agent_envelope(dict) -> str`, `verify_agent_envelope(dict, sig, expected) -> bool` — thin wrappers over `signature_recovery` + canonical-JSON + domain prefix |
| `protocols/communication.py` | `AgentMessage.signature/signer/signature_version`; `signing_payload()` returning the canonical signed dict |
| `routers/messages.py` | `SendMessageRequest.signature/signer/signature_version`; ingress verify hook; `signature_status` in stored record and inbox/history responses |
| `routers/tasks.py` | ✅ shipped (`23ad910d6` + Phase C): `complete`/`fail` require `entry.agent` proof — legacy `signature`/`signed_at` or req-v1 `agent_signature`; `submit` is principal-gated in enforce and stamps `pending` without a lock anchor; `expire-stale`/`queues/{p}/clear` are admin-gated |
| `routers/agents.py` + `routing/agent_discovery.py` | ✅ shipped: `identity_address` field, registration attestation, `PUT /{id}/identity` rotation; Phase C: `PUT /{id}/status` + `POST /{id}/heartbeat` are agent-scoped |
| `config.py` | `AGENT_MSG_SIGNATURE_MODE`, timestamp-skew constant |
| `apps/miner/agent_task_executor.py` | sign outbound envelopes; verify inbound; ignore invalid |
| `cli/aitbc_cli/commands/agent_task.py`, `agent.py` (`agent-msg`) | sign with wallet/dedicated key; `--no-verify` escape hatch for advisory debugging |
| `routers/messages.py` admin surface | ✅ Phase C: `broadcast`, `load-balancer/*`, `peers/*`, `registry/stats` admin-gated in enforce |
| `routers/keys.py` | ✅ Phase C: `keys/register` is agent-scoped and stamps the principal's bound `identity_address` |
| `websocket/agent_stream.py` | ✅ Phase C: `REQUEST_COINS` binds `wallet_address` to the connection's authenticated wallet in enforce |
| `apps/agent-coordinator/tests/` | spoofed sender rejected, tampered payload rejected, replay rejected, rotation honored, advisory-mode passthrough; Phase C: `test_phase_c_auth.py` covers the gates, both escrow signature forms and the coin-request wallet binding |

## 11. Open questions

- Should `agent_id` eventually *derive from* the identity address
  (`agent-<addr[:12]>`) instead of being a free string bound to it? Keeps one
  namespace but breaks existing ids.
- Do we want an HTTP-layer API key *in addition* to envelope signatures for
  `/send` (defense for the coordinator's own resource use, orthogonal to
  sender authenticity)?
- Multi-key agents (active + standby key) — deferred unless rotation pain
  shows up.
- Whether `identity_address` should be provable on-chain
  (`/rpc/identity/register` exists) vs registry-only. On-chain attestation is
  stronger but adds a write per registration; start registry-only.
