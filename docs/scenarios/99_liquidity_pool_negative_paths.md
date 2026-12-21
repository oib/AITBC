# Liquidity Pool Negative Paths

**Level**: Advanced (player lane — fleet replay with funded wallet)
**Status**: draft playbook — seal with live refusal evidence on bc-2 (Refs #4959)
**Prerequisites**: Scenario [01](./01_wallet_basics.md) steps 17–19 (happy-path liquidity); [83](./83_stake_options.md) (wallet-gate refusals on `liquidity-stake` shortcuts); RPC reachable at `8202`
**Estimated Time**: 20 minutes
**Last Updated**: 2026-12-21
**Version**: 0.1 (draft)

**Legs**: 8 (planned — adjust after first replay)

**Gap addressed**: CLI group `aitbc liquidity` (`build-deposit`, `build-withdraw`, `build-claim`, `stakes`) has **no** dedicated play. Happy-path `LIQUIDITY_*` seals live on scenario 01; wallet-gate refusals live in 81/83. This play covers **post-gate** and **build-route** failures for the liquidity pool rail.

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Liquidity Pool Negative Paths

---

## Scenario Overview

Liquidity positions are wallet-signed `LIQUIDITY_DEPOSIT`, `LIQUIDITY_WITHDRAW`, and
`LIQUIDITY_CLAIM` transactions. The `aitbc wallet liquidity-*` commands build, sign,
and submit locally; `aitbc liquidity build-*` returns unsigned txs from
`/rpc/liquidity/build-*` for external signers. Bugs in this surface tend to show up as
**false success** or wrong errors when stakes are missing, locked, or underfunded.

This play documents **must refuse** legs per `docs/scenarios/README.md` (negative-path
convention, #4959). It does **not** replace scenario 01 sealed deposits — it adds the
refusal matrix auditors expect after the Dec mint stream.

### Use Case

Operators and players need evidence that liquidity commands fail closed on bad inputs
and impossible state transitions, with stable exit codes and message shapes.

### What You'll Learn

- Client-side validation on `aitbc liquidity build-*` (sender resolution, amount, fee)
- Read-only stake discovery via `aitbc liquidity stakes`
- Wallet-path refusals after the wallet gate (unknown stake id, locked withdraw)
- How refusal legs differ from wallet-gate-only coverage in scenario 83

---

## Prerequisites

### Tools Required

- AITBC CLI with `aitbc liquidity --help` listing `build-deposit`, `build-withdraw`,
  `build-claim`, `stakes`
- A funded file wallet on the replay host (same class as scenario 01 liquidity legs)
- Optional second wallet with **no** liquidity stakes for cross-address refusal legs

### Setup Required

- Record one real `stake_id` from `aitbc liquidity stakes --wallet-name <funded>` after
  a scenario-01-style deposit, **or** use a deliberately wrong id for refusal legs
- Note lock expiry for any locked deposit before attempting withdraw refusal vs success

---

## Step-by-Step Workflow (draft — fill expected output on replay)

### Step 1: `build-deposit` — missing sender (must refuse)

```bash
aitbc liquidity build-deposit --amount 1 --lock-days 0
```

**Expected (draft):** exit non-zero; message requires `--address` or `--wallet-name`; no HTTP call succeeds with an empty sender.

### Step 2: `build-deposit` — invalid amount (must refuse)

```bash
aitbc liquidity build-deposit --address 0x0000000000000000000000000000000000000001 --amount 0 --lock-days 0
```

**Expected (draft):** exit 1; `Invalid amount` (or equivalent) before build POST.

### Step 3: `build-claim` / `build-withdraw` — unknown stake id (must refuse)

Use a funded `--address` and a stake id that does not exist on chain:

```bash
aitbc liquidity build-claim --address <funded_addr> --stake-id liq_deadbeef00000000
aitbc liquidity build-withdraw --address <funded_addr> --stake-id liq_deadbeef00000000
```

**Expected (draft):** RPC/build error; exit non-zero; **no** line implying claim/withdraw succeeded.

### Step 4: `wallet liquidity-claim` — unknown stake id (must refuse)

```bash
aitbc wallet liquidity-claim --stake-id liq_deadbeef00000000 --wallet-name <funded>
```

**Expected (draft):** refusal after wallet load, before submit — message references missing stake (see staking.py not-found path).

### Step 5: `wallet liquidity-unstake` — withdraw while locked (must refuse)

After a deposit with `--lock-days > 0` that is **still locked**:

```bash
aitbc wallet liquidity-unstake --stake-id <locked_id> --wallet-name <funded>
```

**Expected (draft):** refuse with lock / not-yet-unlocked semantics; no `LIQUIDITY_WITHDRAW` sealed.

### Step 6: `liquidity stakes` — address with no positions (read)

```bash
aitbc liquidity stakes --address 0x0000000000000000000000000000000000000001
```

**Expected (draft):** exit 0; empty list — not an error-shaped success table with fabricated rows.

### Step 7: High-fee guard on build (must refuse)

```bash
aitbc liquidity build-deposit --address <funded_addr> --amount 1 --fee 99999
```

**Expected (draft):** fee guard refusal unless `--allow-high-fee` (same family as other wallet writes).

### Step 8: Double-claim idempotency (must refuse second claim)

After a successful claim on a stake with nothing left to claim, repeat Step 4's claim
with the **real** stake id.

**Expected (draft):** second claim refused or no-op with honest messaging — never a second success line implying new rewards.

---

## Coverage table (fill on replay)

| Leg | Command | Refusal class | exit (TBD) | sealed on-chain |
|-----|---------|---------------|------------|-----------------|
| 1 | `liquidity build-deposit` no sender | validation | | no |
| 2 | `liquidity build-deposit` amount 0 | validation | | no |
| 3 | `liquidity build-*` bad stake id | server gate | | no |
| 4 | `wallet liquidity-claim` bad id | server gate | | no |
| 5 | `wallet liquidity-unstake` locked | server gate | | no |
| 6 | `liquidity stakes` empty | read truthfulness | 0 | no |
| 7 | `build-deposit` high fee | fee guard | | no |
| 8 | repeat claim | idempotency | | no |

---

## See Also

- [README — Must refuse convention](./README.md#must-refuse-negative-path-convention)
- Scenario [81](./81_wallet_options.md) step 6 — wallet-gate liquidity family
- Scenario [83](./83_stake_options.md) — top-level `liquidity-stake` option refusals
- On-chain type row: `LIQUIDITY_*` in README coverage table (sealed on bc-2 via scenario 01)

---

*Draft only — do not treat as frozen evidence until player replay ledger on #4959 or a child SCENARIO-S99 row.*
