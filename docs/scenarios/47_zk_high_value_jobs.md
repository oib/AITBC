# Scenario 47: ZK proofs for high-value jobs

> **v0.14.4+ behavior.** Only `linear-1` is registered in `MODEL_CIRCUITS`;
> any other model (e.g. `llama3.2:3b`) yields `zk_status: unsupported_model`
> → `computation_correct=False` → escrow blocked/refunded. The `verified`/
> `released` expectations below are pre-v0.14.4 — see scenario 34 for the
> corrected refund flow.


**Legs**: 5

## Goal

Submit a high-value AI job that requires a verifiable ZK receipt proof. Confirm the
job only releases escrow after the coordinator generates and verifies a Groth16
proof.

## Preconditions

- Coordinator API running with ZK enabled (`COORDINATOR_ENABLE_ZK_VERIFICATION=true`).
- Active `aitbc-miner` on a shop node with Ollama and the `llama3.2:3b` model.
- Customer wallet with enough AIT for the payment (e.g. `genesis`).
- `receipt_public` circuit files installed under the coordinator's `zk-circuits` tree.
- `node` and the `snarkjs` / `poseidon-lite` node modules available to the coordinator.

## Variables

```bash
CUSTOMER=0xFe2d63FE87Db282083b9159e5857Cac788af9E03
PROVIDER=0xA54B82312beb65D0E90c21717ea372396991Fa36
```

## Step 1: Check ZK service health

```bash
export COORDINATOR_API_URL=http://127.0.0.1:8203
export WALLET=customer-wallet

# Log in once with a funded customer wallet; subsequent commands use the stored token.
aitbc auth login --wallet "$WALLET" --coordinator-url "$COORDINATOR_API_URL"

aitbc zk health
```

Expected output:

```json
{
  "status": "healthy",
  "available_circuits": [
    "receipt_public",
    "receipt_simple",
    ...
  ]
}
```

## Step 2: List available circuits

```bash
aitbc zk circuits
```

Expected output: `enabled: true` and the list of circuits the coordinator can use.

## Step 3: Submit a high-value job with ZK proof required

ZK is not triggered by price by default since #3079 (the threshold defaults to
`-1`); force it with `--zk-proof-required`, `COORDINATOR_ZK_REQUIRE=true`, or a
configured `COORDINATOR_ZK_HIGH_VALUE_THRESHOLD`:

```bash
aitbc ai submit \
  --prompt "ZK high-value job validation" \
  --payment 5 \
  --zk-proof-required \
  --model linear-1 \
  --wallet genesis \
  --buyer-address "$CUSTOMER" \
  --provider-address "$PROVIDER" \
  --coordinator-url http://127.0.0.1:8203 \
  --wait \
  --timeout 240
```

`--model` is required here: the coordinator only runs the ZK circuit for a
circuit-registered model (`linear-1` on the sandbox), and omitting it returns
422. Replayed 14 Dec: with `--model linear-1` the job completes with
`zk_status: verified` and payment released.

Expected result:

```json
{
  "job_id": "<job_id>",
  "state": "COMPLETED",
  "payment_status": "released",
  "escrow_tx_hash": "0x...",
  "result": {
    ...,
    "zk_status": "verified",
    "zk_proof": {
      "proof": { ... },
      "public_signals": [ ... ],
      "circuit": "receipt_public",
      "circuit_hash": "<hash>"
    }
  },
  "status": {
    "zk_status": "verified",
    "zk_proof_id": "<circuit_hash>"
  }
}
```

## Step 4: Re-verify the proof from the CLI

```bash
aitbc zk verify \
  --job-id <job_id> \
  --coordinator-url http://127.0.0.1:8203
```

Expected output:

```json
{
  "verified": true,
  "computation_correct": true,
  "privacy_preserved": true
}
```

## Step 5: Inspect the job status

```bash
aitbc ai status --job-id <job_id> --coordinator-url http://127.0.0.1:8203
```

Expected: `state: COMPLETED`, `payment_status: released`, `zk_status: verified`,
`zk_proof_id` set to the circuit hash.

## What the CLI actually does

- `aitbc zk health` calls `GET /v1/zk/health` and reports whether the service is
  healthy and which circuits are available.
- `aitbc zk circuits` calls `GET /v1/zk/info` and lists `enabled` and
  `available_circuits`.
- `aitbc ai submit --zk-proof-required` sets `job.constraints.zk_proof_required`
  to `true`.
- When the miner completes the job, the coordinator generates a `receipt_public`
  Groth16 proof over the receipt fields and verifies it.
- The `ai status` response includes `zk_status`, `zk_proof_id`, and the full
  `receipt.zk_proof` object.
- `aitbc zk verify --job-id` fetches the job receipt and posts its `zk_proof` to
  `/v1/zk/verify` for an independent re-verification.

## Validation

- `cli/tests/test_zk.py` — 5 tests covering `zk health`, `zk circuits`, and
  `zk verify` from both job receipts and explicit `--proof`/`--public-signals`.
- Live validation on `<hub-node>` + `<node2>` produced a released escrow with
  `zk_status: verified` and a full Groth16 `zk_proof` in the receipt.

## Notes

- The high-value threshold is controlled by `COORDINATOR_ZK_HIGH_VALUE_THRESHOLD`.
  Since #3079 the default is `-1`, which disables the *automatic* amount trigger
  (the only shipped circuit is a toy and the proof binds nothing job-specific,
  so the gate must not carry value by default). Explicit requirements —
  `COORDINATOR_ZK_REQUIRE=true` or a job's `zk_proof_required` constraint —
  still gate. Set the threshold to `0` to always require ZK, or a positive AIT
  amount to gate high-value jobs.
- Verification is disabled by default unless `COORDINATOR_ENABLE_ZK_VERIFICATION=true`
  is set in the coordinator's environment.
- The `receipt_public` circuit is the default. Other circuits can be selected on
  the `/v1/zk/generate` and `/v1/zk/verify` endpoints, but the job pipeline uses
  the receipt circuit.
- If ZK proof generation or verification fails on delivered work, the escrow is
  parked as `settlement_failed` for operator review (#3079) — the sweeper never
  auto-refunds delivered work, and only provider-attributable output failures
  (`output_mismatch`, `output_unparseable`) may slash a bond. A ground-up ZK
  redesign (real commitments binding job/escrow/miner/chain/nonce and the
  miner's output) is tracked separately and explicitly out of scope here.
