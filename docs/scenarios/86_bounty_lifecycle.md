# Bounty Lifecycle — deploy → submit → verify (BOUNTY_PAYOUT) + expire (BOUNTY_REFUND)

**Level**: Advanced (operator lane)
**Status**: ✅ **Exercised on bc-2 (28 Oct)** — `BOUNTY_LOCK` @8904 `0x49dc1b37`, `BOUNTY_PAYOUT` @8908 `0x693ef99a`, `BOUNTY_LOCK` #2 @8908 `0xa3a804f3`, `BOUNTY_REFUND` @8912 `0xf8c98983` — all `payload.auth`-signed, 3 attestations, roots verified
**Prerequisites**: v17 armed (`STATE_TRANSITION_V17_HEIGHT` set, head past the pin)
**Estimated Time**: 30 minutes + seal time
**Last Updated**: 2026-11-21
**Version**: 1.1

**Legs**: 5

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Bounty Lifecycle

---

## Scenario Overview

The bounty lifecycle is **operator-signed** — since `3465dc438` the
`aitbc bounty` group (`deploy`/`submit`/`verify`/`dispute`/`expire`/`status`)
is the operator-facing surface; the curl evidence below predates it and
remains the sealed-proof reference. The coordinator-api's full bounty
router is **dead code**
(`main.py` mounts only the `bounty_flat` stub — `POST /bounties` etc.
in `contexts/bounty/routers/bounty.py` are never served). The working
path is the **signed node-RPC** `/v1/bounty/*` surface on `hub:8202`
with a body signed by `AGENT_ECONOMICS_OPERATOR_KEY`. This play runs
both halves of the lifecycle so both revived record types seal:

- deploy → submit → verify → **`BOUNTY_PAYOUT`** seals
- deploy → expire → **`BOUNTY_REFUND`** seals

**v17 gate:** the bounty endpoints answer **HTTP 410** while the next
block height resolves below `STATE_TRANSITION_V17_HEIGHT`; they go live
at/after the pin. Unsigned `payload`-less bodies are rejected outright —
the emissions seal only carrying a verified operator signature
(`BOUNTY_PAYOUT`/`BOUNTY_REFUND` were unsealable unsigned under v9–v16;
strict-xfail pins in `test_v9_type_coverage_replay.py` document that
defect). The operator-signature check runs **before** the armed-check, so
an unsigned body always answers **403 "Operator signature required"** —
the 410 only surfaces on a *signed* body while unarmed.

### Prerequisites

- node RPC reachable at `hub:8202` with `AGENT_ECONOMICS_OPERATOR_ADDRESS`
  configured on the rpc unit (the verifying side)
- `AGENT_ECONOMICS_OPERATOR_KEY` available to the signing script (the
  reference below reads it on hub)
- a funded escrow/lock source wallet for the deploy steps
- head ≥ `STATE_TRANSITION_V17_HEIGHT` (else every play returns 410)

---

## Operator path: `aitbc bounty` CLI → signed node RPC

The `aitbc bounty` group (`deploy`/`submit`/`verify`/`dispute`/`expire`/
`status`, since `3465dc438`) is the operator-facing surface: each write
command builds the body, signs it with the operator wallet
(canonical JSON → keccak256 → secp256k1 — the same scheme the node
verifies against `AGENT_ECONOMICS_OPERATOR_ADDRESS`), and POSTs to
`/v1/bounty/*`. Pass `--wallet-name <operator>` and `--rpc-url
http://hub:8202` (or rely on config) on every call.

```bash
RPC=http://hub:8202   # node RPC on hub
aitbc bounty deploy --bounty-id <id> --amount 1 --rpc-url "$RPC" --wallet-name <operator-wallet>
# every bounty command takes --rpc-url/--chain-id/--wallet-name via its operator options
```

### Step 1: Confirm the gate is open

An unsigned probe still answers **403 "Operator signature required"** —
the signature gate fires before the armed-check, so 410 is only
observable on a *signed* body while unarmed. Do not proceed until a
properly signed request succeeds.

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$RPC/v1/bounty/deploy" -H 'content-type: application/json' -d '{}'
```

**Expected:** `403`.

### Step 2: Deploy a bounty → `BOUNTY_LOCK`

```bash
aitbc bounty deploy --bounty-id <bounty_id> --amount 1 --memo 'play bounty' \
  --deadline-height <head+N> --rpc-url "$RPC" --wallet-name <operator-wallet>
```

`--amount` is in **AIT** (the CLI converts to units); `--bounty-id` and
`--deadline-height` are optional — omit the id and one is generated,
omit the deadline and the bounty may be expired at any height. A
`BOUNTY_LOCK` seals moving the reward into bounty escrow. Record the
`bounty_id` from the response.

### Step 3: Submit work

```bash
aitbc bounty submit --bounty-id <bounty_id> --submission-id <sub_id> \
  --memo 'ipfs://solution' --rpc-url "$RPC" --wallet-name <operator-wallet>
```

`--submission-id` is generated when omitted; `--user-address` defaults
to the signing wallet (the submitter).

### Step 4: Verify the submission → `BOUNTY_PAYOUT`

```bash
aitbc bounty verify --bounty-id <bounty_id> --submission-id <sub_id> \
  --rpc-url "$RPC" --wallet-name <operator-wallet>
```

Add `--reject` for a negative verdict. The node re-verifies the operator
`payload.auth` and emits a `BOUNTY_PAYOUT`, which seals and pays the
worker.

### Step 5: Deploy a second bounty, then expire → `BOUNTY_REFUND`

Deploy as in step 2 with `--deadline-height` only a few blocks ahead —
the record stores it on `bounty_contract.deadline_height` (and on the
sealed `BOUNTY_LOCK` payload). Expiry is gated on it: `/expire` answers
**409 "deadline not reached: expires at height N, current M"** while the
chain head is below the deadline, and succeeds once `head >=
deadline_height`. A bounty deployed **without** `--deadline-height`
keeps the legacy semantics — it may be expired at any height. Once the
deadline has passed:

```bash
aitbc bounty expire --bounty-id <bounty_id> \
  --rpc-url "$RPC" --wallet-name <operator-wallet>
```

A `BOUNTY_REFUND` seals returning the escrowed reward to the funder.

`aitbc bounty dispute --bounty-id <id> --submission-id <sub> --reason <text>`
marks a submission disputed when verification is contested.

### Sealed-proof reference: the raw signed-body flow

The pre-CLI curl flow (still what the node verifies on the wire) is kept
here for reference — the CLI performs exactly these steps internally:

1. Strip `signature` from the payload.
2. Canonical JSON: `json.dumps(payload, sort_keys=True, separators=(",", ":"))`.
3. `digest = keccak256(canonical_bytes)`; sign via eth_keys
   `sign_msg_hash` with `AGENT_ECONOMICS_OPERATOR_KEY`.
4. Attach the hex signature as `signature` and POST to the node RPC.

Working reference implementation: `hub:/root/v17-bounty_cycle.py`
(operator-held, not in the repo) — it already exercises the full cycle
above; the annotations below record what each call does on-chain.

---

## Validation

```bash
# sealed records on the hub node
sqlite3 /var/lib/aitbc/data/<chain_id>/chain.db \
  "SELECT block_height, type, sender, recipient FROM transaction \
   WHERE type IN ('BOUNTY_LOCK','BOUNTY_PAYOUT','BOUNTY_REFUND') ORDER BY rowid DESC LIMIT 10;"

# on-chain transfer view — `found:false` means no BOUNTY_* rows for the id (#2451)
aitbc bounty status --bounty-id <bounty_id> --rpc-url "$RPC" --json
```

**Expected:**

- `BOUNTY_LOCK` after step 2 and step 5's deploy
- `BOUNTY_PAYOUT` after step 4 — recipient = worker wallet
- `BOUNTY_REFUND` after step 5 — recipient = funder wallet
- All three rows carry a non-empty auth signature on the payload

---

## Related Resources

- [On-chain record coverage](./README.md#on-chain-record-coverage)
- [v17 activation runbook](https://gitea.bubuit.net/oib/aitbc-ops/src/branch/main/docs/ops/v17-activation-runbook.md) — gate semantics
- [v17 resolution](../design/v9-unsigned-protocol-transfers.md#v17-resolution--option-1-implemented-staking--bounty) — why these types revive
- [Agent staking lifecycle](./87_agent_staking.md) — same operator-signing machinery

---

*Last updated: 2026-11-21*
*Version: 1.1*
