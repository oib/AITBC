# Customer and Shop Dashboards

**Level**: Beginner
**Prerequisites**: [Scenario 07 AI Job Submission](./07_ai_job_submission.md), [Scenario 34 Hub↔Customer Node End-to-End](./34_hub_customer_node_e2e.md)
**Estimated Time**: 10 minutes
**Last Updated**: 2026-08-23
**Version**: 1.0

**Legs**: 5

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Customer and Shop Dashboards

---

## See Also

- **Previous Scenario**: [Scenario 52 Wallet Key Mismatch Recovery](./52_wallet_key_mismatch.md)
- **Feature Documentation**: [Dashboard CLI source](../../cli/aitbc_cli/commands/dashboard.py)
- **Closed cycle**: [DESIGN_CYCLE.md](../DESIGN_CYCLE.md) P1.2

---

## Scenario Overview

This scenario exercises the two operational dashboards that the CLI exposes through `aitbc dashboard`. Both views talk to live node services: the customer view reads the coordinator API for jobs and the wallet daemon for balances; the shop view reads the coordinator for monitoring metrics, miner jobs/earnings, and market offers, the local GPU service for hardware, and the wallet daemon for balances.

> **Live vs. simulated:** The dashboards are **live** when the coordinator, wallet daemon, and (for the shop) GPU/market services are reachable. If a service is down, the command logs a warning and omits that section; it does **not** fall back to simulated data.

### Use Case

A customer wants to see recent jobs, payment statuses, and wallet balances. A shop operator wants to see assigned jobs, published market offers, local GPUs, and earnings. Both use the same `aitbc dashboard` group. Customer views authenticate with `aitbc auth login`; shop miner-only sections authenticate with the miner service API key provisioned on the shop node.

### What You'll Learn

- How to authenticate customer dashboard calls with `aitbc auth login` and shop miner calls with the miner service key
- How to view the customer dashboard with `aitbc dashboard customer`
- How to view the shop dashboard with `aitbc dashboard shop`
- Which services each dashboard depends on
- What to check when a section is empty or missing

---

## Prerequisites

### Knowledge Required

- Hub vs shop roles
- `aitbc auth login` workflow

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`

### Setup Required

- A funded wallet
- A customer role with `aitbc auth login --wallet customer-wallet`
- A shop node whose miner service key is provisioned in the environment,
  `/etc/aitbc/aitbc-miner.env`, or the miner unit (`MINER_API_KEY`/`MINER_API_KEYS`;
  `MINER_AUTH_TOKEN`/`AITBC_API_KEY` legacy aliases are also read)
- At least one submitted AI job and one published market offer for meaningful output

---

## Step-by-Step Workflow

### Step 1: Customer dashboard

On the hub or a follower pointed at the hub:

```bash
aitbc auth login --wallet customer-wallet
aitbc dashboard customer
```

**Expected output:** a table or JSON summary with:

- `total_jobs`
- `job_states` breakdown (`pending`, `running`, `completed`, `failed`)
- `payment_statuses` breakdown (`escrowed`, `paid`, `released`, `skipped`)
- `recent_jobs` with `Job ID`, `State`, `Payment`, `Model`, and `Created`
- `wallets` with `Wallet`, `Address`, and `Balance`

If the output is empty, check:

```bash
aitbc auth status
aitbc ai jobs
aitbc wallet list
```

A 403 or empty `recent_jobs` usually means the client token is missing or the wallet has the wrong role.

### Step 2: Shop dashboard

On the shop node:

```bash
aitbc dashboard shop
```

The shop view reads the miner service key automatically on the shop node.
Do not use `aitbc auth login --credential-name miner` for this: wallet
login mints only admin/client JWTs, and the storage-slot name does not
change the server-issued role.

**Expected output:** a table or JSON summary with:

- `miner_id` (defaults to `NODE_ID` or hostname)
- `network_jobs_total`, `network_jobs_completed`, `network_jobs_pending`, `network_jobs_failed`
- `miners_total`, `miners_online`
- `gpus_found`
- `offers_published`
- `shop_assigned_jobs`
- `market_offers` with `Plugin ID`, `Model`, `Price`, `Status`, `Rating`
- `wallets` with `Wallet`, `Address`, `Balance`
- `earnings` with `total`, `paid`, `pending`

If `offers_published` or `market_offers` is empty, check:

```bash
aitbc market list
aitbc market offer --service-type ollama --model-or-variant llama3.2:3b --price 0.001 --unit per_1k_tokens --gpu-device 0
```

If `gpus_found` is 0, check the `aitbc-gpu` service:

```bash
aitbc gpu discover
aitbc system status
```

### Step 3: JSON output for scripts

Both commands support `--output json`:

```bash
aitbc --output json dashboard customer
aitbc --output json dashboard shop
```

This is the recommended format for automated checks, e.g. verifying that `offers_published > 0` after a shop restart.

### Step 4: Web dashboards (browser)

The same two views exist on the public site at `/dashboard/` (customer) and
`/shop/` (shop) — also reachable as `/customer-dashboard.html` and
`/shop-dashboard.html`. Unlike the CLI, a browser has no `aitbc auth login`
session, so the pages run in two modes:

- **Anonymous** — public network data only: market-wide jobs
  (`/v1/market/jobs`), registered GPUs (`/v1/market/gpu/list`), offers,
  explorer analytics, and public RPC account balances.
- **Operator credential** — pasting a credential into the on-page field
  unlocks the per-account views through the existing auth middleware:
  an auth token (from `aitbc auth login`, sent as `Authorization: Bearer`)
  for `/v1/jobs`, or a miner API key (sent as `X-Api-Key`) for
  `/v1/miners/*` and `/v1/monitoring/*`. The credential lives in
  `sessionStorage` only.

The coordinator's per-customer and per-miner routes stay auth-gated for
anonymous callers by design — the public panels read from the open market
and explorer surfaces instead.

### Step 5: Dashboard validation after a service restart

After restarting the shop role, run:

```bash
aitbc system status
aitbc dashboard shop
```

The dashboard should recover its values as services come online. If a section is still empty after 30 seconds, check the relevant service logs:

```bash
journalctl -u aitbc-coordinator-api -u aitbc-market -u aitbc-gpu -u aitbc-wallet -n 50
```

---

## Validation

- `aitbc dashboard customer` shows the authenticated customer's jobs and wallet balances.
- `aitbc dashboard shop` shows the authenticated shop's offers, GPUs, assigned jobs, and earnings.
- `--output json` returns a parseable object for both views.
- Restarting the shop services and re-running `aitbc dashboard shop` repopulates the dashboard without simulated data.
- `/dashboard/` and `/shop/` render real market/network data for an anonymous browser; pasting a valid token or miner key switches the per-account panels to the operator's own data.

---

## Cleanup

- No cleanup required; dashboard commands are read-only.

---

## Important notes

- The customer view requires a client JWT with `role: client` from `aitbc auth login --wallet <wallet>`. The shop view's miner-only sections require miner authentication; in practice that is the miner service `X-Api-Key`, not a wallet-login JWT.
- The dashboards do **not** use mock or simulated data. Empty sections indicate the backing service is unreachable or the wallet has no data, not a CLI fallback.
- P1.2 (customer/shop dashboards talking to live APIs) is satisfied by `aitbc dashboard customer` and `aitbc dashboard shop` plus the matching web views at `/dashboard/` and `/shop/`.
