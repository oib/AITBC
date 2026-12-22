# Hub↔Customer Node End-to-End

**Level**: Intermediate
**Prerequisites**: [Scenario 33 Exchange Financial Correctness](./33_exchange_financial_correctness.md), [Scenario 07 AI Job Submission](./07_ai_job_submission.md)
**Estimated Time**: 25 minutes
**Last Updated**: 2026-12-22
**Version**: 1.6

**Legs**: 12

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Hub↔Customer Node End-to-End

---

## See Also

- **Previous Scenario**: [Scenario 33 Exchange Financial Correctness](./33_exchange_financial_correctness.md)
- **Next Scenario**: [Scenario 35 Fire-and-Forget Logging (B10/B11)](./35_fire_and_forget_logging_b10_b11.md)
- **Closed cycle**: [DESIGN_CYCLE.md](../DESIGN_CYCLE.md)
- **Feature Documentation**: [Service Ports Reference](../reference/SERVICE_PORTS.md)

---

## Scenario Overview

> **Fleet replay vs. public follow-along:** Step commands and wallet names below match the operator’s **live fleet replay** on `hub.aitbc` / `node0` / `node2` (real services, real chain). Anyone cloning from the **public GitHub mirror** should treat hostnames, addresses, and funded wallets as examples — substitute your hub URL, API keys, and wallets; behavior is the same once your node roles match [service selection](../getting-started/setup-service-selection.md).

> **Live vs. simulated:** This is the live product path. `aitbc ai`, `aitbc market`, `aitbc wallet`, and `aitbc bridge` are **live** when the hub services are running. `aitbc exchange-island` and `aitbc reputation` steps may fall back to `(Simulated)` output if the exchange or reputation services are not reachable.

This is the product path: a customer CLI on the hub (or a follower pointed at the hub) pays a shop miner for an Ollama job; escrow releases on-chain; the shop republishes a GPU software offer.

Hub RPC/coordinator/exchange often bind `127.0.0.1`. Public access is nginx (`https://hub.example.net/…`) or an SSH tunnel — not raw LAN `:8202`. The CLI should use configured hub URLs (`HUB_DISCOVERY_URL` / `HUB_P2P_HOST` / `HUB_RPC_URL`), not hardcoded localhost (A6).

### Use Case

Prove tokens → job → GPU → `ESCROW_RELEASE` → market offer on the live two-node island.

### What You'll Learn

- How to point `aitbc` at the hub and log in with `aitbc auth login`
- How to submit unpaid and paid jobs with `aitbc ai`
- How to accept a completed job and release escrow with `aitbc ai accept`
- How to submit high-value jobs that receive a verified ZK receipt proof
- How to check escrow with `aitbc wallet` / `aitbc account`
- How to publish and list GPU offers with `aitbc market`, including live trust scores
- How to view reputation with `aitbc reputation`
- How to use `aitbc dashboard customer` and `aitbc dashboard shop`
- How to health-check the bridge and exchange from the CLI

---

## Prerequisites

### Tools Required

- `aitbc` on both hub and shop
- A funded wallet for the customer and a funded provider wallet on the shop
- `aitbc auth login` to obtain a client JWT (or a pre-created client token for scripts)

### Setup Required

- Hub: coordinator, wallet, exchange, explorer
- Shop: miner, GPU, Ollama `llama3.2:3b`, funded provider wallet (e.g. `test-wallet-3`)
- Buyer: genesis or another funded wallet

---

## Step-by-Step Workflow

### Step 1: Identify the hub

On the hub:

```bash
hostname
aitbc version
aitbc explorer chain-head
```

**Expected output (live):** hostname `hub.example.net`, CLI `2026.0.0` (`aitbc version`), a chain height that the shop will match.

### Step 2: Know the bind / public path

Hub `8202/8203/8106/8107` are typically `127.0.0.1`. Options:

1. Run customer CLI **on the hub** (this play).
2. SSH tunnel: `ssh -L 8202:localhost:8202 -L 8203:localhost:8203 -L 8106:localhost:8106 user@hub.example.net`
3. nginx public URLs for market / miner callbacks.

Do not assume shop can `curl` hub LAN ports.

### Step 3: Configure the customer CLI

```bash
aitbc config show
aitbc config set --key coordinator_api_url --value https://hub.example.net/c/v1
```

On a follower, set hub discovery in `/etc/aitbc/node.env` (`HUB_DISCOVERY_URL`, `HUB_RPC_URL`, `HUB_P2P_HOST`). `aitbc config set` currently knows `coordinator_api_url`, `agent_coordinator_url`, `api_key`, `timeout` — other URLs come from those env files.

Log in to obtain a client JWT:

```bash
aitbc auth login --wallet default
aitbc auth status
```

**Expected output:** `Logged in as 0x...`, `client` credential stored in `~/.aitbc/credentials.json`.

For scripted use you can still pass `--api-key "$CLIENT_JWT"`, but `aitbc auth login` is the documented path for operators.

### Step 4: Connectivity through CLI (not a port loop)

```bash
aitbc explorer chain-head
aitbc bridge health
aitbc wallet list
aitbc exchange-island rates
```

**Expected output:** chain head, bridge healthy, wallets listed, exchange rates or a labeled simulated fallback.

> **Island prerequisite:** `exchange-island` commands need island credentials (`~/.aitbc/island_credentials.json`) on customer/follower nodes — run `aitbc node island join` first, or the command errors `Island credentials not found`. On the hub no join is required. The orderbook is `sim_*`-seeded on this fleet: the API is live but the book entries are simulated.

### Step 5: Unpaid job (unpriced-work control)

```bash
aitbc ai submit --prompt "Cross-node unpaid job" --wait --timeout 120
aitbc ai status --job-id "$JOB_ID"
aitbc ai jobs --limit 5
```

**Expected output:** the job is **dispatched and executes** — `QUEUED` → `RUNNING` → `COMPLETED` on a live miner, with `payment_id`/`payment_status` null. Unpriced work (no payment terms at all) is deliberately dispatchable: the G4 gate (`_payment_blocks_dispatch`) only holds a job that *carries* payment terms which never reached `escrowed` — the freeloader hole scenario 25 describes is a **priced** job running without escrow, which stays refused. A job submitted with `--payment`/`--amount` but no secured escrow sits `QUEUED` until expiry instead (#2224). Use Step 8 for the paid path.

### Step 6: Bridge validation from CLI

```bash
aitbc bridge health
aitbc bridge lock --target-chain "" --sender 0xabc --recipient 0xdef --amount 10 --signature 0x123
```

**Expected output:** health OK; lock aborted / 422 (empty chain). Same B13 check as scenario 22.

### Step 7: Exchange from CLI

```bash
aitbc exchange-island orderbook --pair AIT/ETH --limit 10
aitbc exchange-island orders --status open
```

**Expected output:** book/orders. Do not POST `/v1/exchange/orders`.

### Step 8: Paid job + escrow + on-chain settlement

> **`--provider-address` must be the LIVE miner wallet.** The coordinator refuses to dispatch a job whose provider constraint doesn't match a registered miner — a stale address leaves the job `QUEUED`/`escrowed` until TTL expiry refunds it (#2327: two 15 AIT legs stranded ~30.3 AIT this way on 20 Nov). Discover it on the shop node before submitting:
>
> ```bash
> ssh node2 'grep MINER_WALLET_ADDRESS /etc/aitbc/aitbc-miner.env'
> ```
>
> Current live value (verify — it changes with miner re-provisioning): `0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2` (`aitbc-miner-1`).

On the hub:

```bash
aitbc ai submit --prompt "Cross-node paid job test" \
  --payment 1.0 \
  --wallet default \
  --buyer-address <customer-0x-address> \
  --provider-address 0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2 \
  --wait --timeout 180
```

**Expected output:** `payment_status: escrowed`, then `COMPLETED` with `payment_status: pending_acceptance` while the customer acceptance window is open — the wait loop then auto-accepts, so the job ends `payment_status: released`. Confirm with `aitbc ai status --job-id "$JOB_ID"`.

> **`--wait` auto-accepts:** when the job reaches `COMPLETED` with payment `escrowed`/`pending_acceptance`, the wait loop already POSTs `/v1/jobs/{id}/accept` — running `ai accept` afterwards returns **409 `job has no payment awaiting acceptance`**, which is the expected no-op, not a flow error. The explicit `accept` below is only for jobs submitted *without* `--wait` or when the auto-accept failed (status still `pending_acceptance`).
>
> **Telemetry gap fixed:** `--buyer-address` is carried in the escrow payload and the job record now echoes it — `buyer_address` is read back from the payment `meta_data` (`jobs.py`), so `ai status`/`ai results` report the real buyer address instead of `null`.

Release the escrow explicitly **only if `ai status` still shows `pending_acceptance`** (non-`--wait` submission or a lost auto-accept race) with the `accept` command. The release travels via the coordinator's buyer-bound JWT relay `POST /v1/escrow/release` (see [escrow-relays runbook](../ops/escrow-relays.md)) — the CLI-uses-relay path is **planned** under ESCROW-RELEASE-2; until it lands the call uses the settlement node's rpc directly:

```bash
aitbc ai status --job-id "$JOB_ID"   # skip the next line if already 'released'
aitbc ai accept --job-id "$JOB_ID"  # only while payment_status is pending_acceptance
```

**Expected output:** `payment_status: released` after the customer accepts the result.

Inspect the result:

```bash
aitbc ai results --job-id "$JOB_ID"
```

On the shop (or any CLI that talks to the hub wallet/RPC):

```bash
aitbc wallet balance --name test-wallet-3
aitbc wallet transactions --name test-wallet-3
aitbc account get --address 0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2
```

`aitbc account list` on the same RPC is a read-only counterpart that lists the accounts the node knows:

```bash
aitbc account list
```

**Expected output:** provider balance includes the 0.9750 AIT release (1.0 minus fee); an `ESCROW_RELEASE` tx; `account get` shows compute-seconds (3510 per 0.975 AIT). `account list` returns a table of on-chain accounts.

Live replay 2026-08-20: job `4ad8e281871640fa8b1b25716c92c2c8`, release `0xa6dab9b7…` in hub block **7548**, `test-wallet-3` **1.9500 AIT** after two releases.

### Step 9: GPU market offer from the shop

On `<node2>` as the `aitbc` user (island credentials are `aitbc:aitbc` mode 600; `blockchain-secrets.env` is root:600 — do not chown as a workaround):

```bash
aitbc market offer --service-type ollama --model-or-variant llama3.2:3b --price 0.001 --unit per_1k_tokens --gpu-device 0
```

On the hub/customer:

```bash
aitbc market list --service-type ollama
```

**Expected output:** `llama3.2:3b` @ `0.00100000 per_1k_tokens`, Node ID `<node2>`, plus an on-chain `GPU_MARKET` hash. Offers published by registered agents show a live trust score (e.g. `Rating: 0.68 trust`) instead of the local review count.

### Step 10: Dashboard validation

> **Wallet/host scoping (20 Nov 2026, #2334):** `dashboard customer` is scoped to the wallet that owns the stored `client` JWT **on the host where the CLI runs** — jobs are filtered by `client_id == user.sub`, and wallet balances come from the *local* wallet daemon. The buyer in this play is **node0's** `default` wallet, so the customer view must run **on node0** (after `aitbc auth login --wallet default` there). Running it on the hub shows only the hub wallet's jobs — legitimately empty for this play, not an error.

Customer view (on `<node0>` as `aitbc`, after `aitbc auth login --wallet default`):

```bash
aitbc dashboard customer
```

Shop view (on `<node2>` as `aitbc`):

```bash
aitbc dashboard shop
```

**Expected output:** customer summary shows the buyer's jobs (e.g. the Step 11 `linear-1` job `COMPLETED`/`released`), payment statuses and node0 wallet balances; shop summary shows market offers, wallet addresses, and network job/miner counts. The customer view needs a stored `role: client` JWT. The shop view's miner-only sections use the miner service API key provisioned on node2; `auth login` does not mint miner-role credentials.

### Step 11: High-value ZK receipt proof

With `COORDINATOR_ENABLE_ZK_VERIFICATION=true` and `COORDINATOR_ZK_HIGH_VALUE_THRESHOLD=10`, a paid job above the threshold receives a verified ZK receipt proof before escrow release. You can also force a proof with `--zk-proof-required`.

> **Circuit coverage matters:** the only registered circuit is `linear-1` (trivial y=2x+1). `--model llama3.2:3b --zk-proof-required` returns `zk_status: unsupported_model`, escrows, then **ESCROW_REFUND**s — and because the threshold is 10, *any* paid job ≥10 AIT on an unregistered model auto-refunds the same way. Use `linear-1` for this step.
>
> **TEE high-value gate — REMOVED (#2375, 21 Nov 2026):** the gate described below no longer exists; only the ZK receipt gate applies at any amount. Historical note: a *second* gate fires at the same default threshold — `COORDINATOR_TEE_HIGH_VALUE_THRESHOLD` (10 AIT) requires a TEE attestation quote before release, independent of the ZK proof. There is no registered enclave on the fleet (same infrastructure gap that holds S44/S46), so **any paid job ≥10 AIT fails `tee_quote_missing` and auto-refunds** — verified live on job `4f6094c7…` (15 AIT, `zk_status: verified`, refunded @33157). This step therefore uses `--payment 5` with `--zk-proof-required`: the ZK rail is exercised identically (the flag forces the proof regardless of amount) while staying under the TEE threshold. Revisit the amount only when real enclave infrastructure exists.
>
> **Provider:** `aitbc-miner-1` executes `linear-1` locally as a deterministic circuit since #2330 (`eeb0f2a56`) — no Ollama model needed. Discover the live provider wallet with `aitbc wallet list` / miner env `MINER_WALLET_ADDRESS` (`0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2` as of 20 Nov 2026) rather than trusting a hardcoded address.

On the hub:

```bash
aitbc ai submit --prompt "High-value ZK test" \
  --payment 5 \
  --wallet default \
  --provider-address 0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2 \
  --model linear-1 \
  --zk-proof-required \
  --wait --timeout 300
```

**Expected output:** `state: COMPLETED`, `payment_status: released`, `zk_status: verified`, `zk_proof_id: <circuit-hash>`.

Verify the stored proof:

```bash
aitbc zk verify --job-id "$JOB_ID"
```

**Expected output:** `verified: true`, `computation_correct: true`, `privacy_preserved: true`.

See [Scenario 47: ZK Proof for High-Value Jobs](./47_zk_high_value_jobs.md) for full details.

### Step 12: Reputation and trust-aware market ranking

After jobs complete, the coordinator updates the provider's reputation score:

```bash
aitbc reputation leaderboard
aitbc reputation trust-score --agent-id aitbc-miner-1
```

**Expected output:** `aitbc-miner-1` ranked with a composite `trust_score`
reflecting its accumulated job/feedback history. Levels are score-derived:
beginner <400, intermediate 400–599, advanced 600–749, expert 750–899,
master ≥900 — the exact value is data-dependent (live replay 20 Nov:
433.39 / intermediate), so do not assert a fixed threshold.

`aitbc market list` sorts by this live trust score when available, and the `Rating` column shows e.g. `0.68 trust` for agent offers instead of the local review count. Local service offers still display their `avg_rating`.

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Log in with `aitbc auth login` and use stored credentials for customer views; use the provisioned miner service key for shop miner-only views
- Run the inner loop with `aitbc` only (config, auth, ai, zk, wallet, account, market, reputation, dashboard, bridge, exchange-island)
- Accept a completed job and release escrow with `aitbc ai accept`
- See `ESCROW_RELEASE` in the provider wallet
- List the shop GPU offer from the hub and see live trust scores
- Submit high-value jobs that generate and verify a ZK receipt proof
- Inspect provider reputation with `aitbc reputation`
- Explain why raw hub LAN ports time out

---

## Validation

```bash
# Logs only — not the play
journalctl -u aitbc-coordinator-api --since "10 min ago" --no-pager | grep -c job_id || true
journalctl -u aitbc-miner --since "10 min ago" --no-pager | grep -i completed || true
```

Market and escrow automated e2e validation:

```bash
# Run against a node where both market and blockchain RPC are up.
# Set E2E_NODE_WALLET_ADDRESS to the node wallet that receives escrow locks.
# E2E_MARKET_API_KEY (or MARKET_API_KEY) carries the market's user-tier key —
# gated market routes answer 401 without it (#4955); on an auth-disabled mesh
# it can be omitted. E2E_BLOCKCHAIN_API_KEY (or BLOCKCHAIN_RPC_API_KEY)
# carries the node's RPC key for keyed routes like GET /rpc/escrow/{job_id}.
E2E_NODE_WALLET_ADDRESS=ait1fe2d63fe87db282083b9159e5857cac788af9e03 \
  BLOCKCHAIN_URL=http://localhost:8202 \
  MARKET_URL=http://localhost:8102 \
  E2E_MARKET_API_KEY=<market-user-api-key> \
  E2E_BLOCKCHAIN_API_KEY=<blockchain-rpc-api-key> \
  JWT_SECRET=<coordinator-jwt-secret> \
  pytest tests/e2e/test_market_escrow.py -v -m e2e --timeout=300
```

This suite exercises the same market offer, booking, and escrow lock/release endpoints the product path uses. Tests that require the node wallet or on-chain settlement are skipped automatically when those are not configured.

Auth and ZK validation:

```bash
aitbc auth status
aitbc zk verify --job-id "$ZK_JOB_ID"
```

---

## Related Resources

- [DESIGN_CYCLE.md](../DESIGN_CYCLE.md)
- [Service Ports Reference](../reference/SERVICE_PORTS.md)
- [Next Scenario: Fire-and-Forget Logging (B10/B11)](./35_fire_and_forget_logging_b10_b11.md)

---

*Last updated: 2026-12-22 (header/footer sync; fleet-replay note; ZK cross-link)*
*Version: 1.6*
