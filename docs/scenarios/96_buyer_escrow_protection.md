# Buyer Escrow Protection

## Navigation Path

**Home** > **Scenarios** > **Buyer Escrow Protection**

## Scenario Overview

### Use Case

A buyer hires services on the market. Things go wrong — the wrong command is
used, the job never executes, the operator wants out early, or nobody ever
settles. This scenario proves the buyer-protection shape of the escrow
system: money cannot be locked by a type-confused command, manual refunds
work before expiry, the chain backstop refunds automatically after expiry,
and refund operations are idempotent.

### What You'll Learn

- How the market CLI type-guards offers against wrong service commands
- How to manually refund a live escrow before expiry
- How the automatic expiry backstop behaves and what latency to expect
- How refund idempotency protects against double-refund mistakes
- What truthful failure shapes look like on the money path (domain errors,
  never opaque 500s)

## Prerequisites

### Knowledge Required

- Basic market flow (offer discovery, escrow lock, release)
- Wallet operations

### Tools Required

- `aitbc` CLI on a node with a funded buyer wallet
- A live software-service offer (e.g. whisper or ffmpeg) on the mesh

### Setup Required

- **Sandbox meshes only** (`aitbc-test-*`, drill, drill2, fuzz) with sandbox
  wallets — never fleet/production nodes or real-funds wallets. Paid
  refund/settlement legs against live wallets are out of scope.
- A funded buyer wallet with enough balance for the escrow locks below
- A valid coordinator token (`aitbc auth login` with post-#4508 code —
  tokens provisioned before that fix carry no relogin metadata and cannot
  silently renew)

### Spend and isolation

- Lock amount per leg: **0.02 AIT** (the 13 Dec sandbox play's per-leg
  figure, recorded in `scenarios/spend-table.md`). A whisper/ffmpeg hire
  bills far less (~0.002–0.02 AIT metered); the lock is the exposure cap.
- Every leg must stay on a sandbox mesh — check `aitbc node info` /
  context before any paid command. Fleet and production plays need an
  explicit operator go and a spend-table entry first.
- Total scenario spend is bounded by the leg count: Steps 1–4 use at most
  two locks (~0.04 AIT); Step 5's short-TTL probe adds one more (~0.02 AIT).

## Step-by-Step Workflow

### Step 1: Confirm wrong-type offers cannot lock escrow

Pick a whisper offer and deliberately invoke the ffmpeg command against it:

```bash
aitbc market process --offer-id-or-plugin-id <whisper-offer-id> --input-file /dev/null
```

**Expected**: immediate rejection before any chain interaction —
`Offer <id> is service_type 'whisper', not 'ffmpeg' — use 'aitbc market
transcribe' for this offer`. No escrow lock transaction appears on-chain.
The rejection names the correct command surface.

### Step 2: Run a correct hire and observe honest settlement semantics

Use the correct command (`aitbc market transcribe --audio-file ...` for
whisper). If a release is attempted before the escrow mirror adopts the
payment, expect a truthful domain-level 400 — never an opaque HTTP 500 and
never a false chain rejection. A correctly timed release prices at the exact
attested metered cost, and the change refund (lock − billed − fee) seals
within a few blocks, exact to the unit.

### Step 3: Exercise the manual refund path

For a job that cannot or should not settle (cancelled/failed execution),
refund the escrow explicitly:

```bash
aitbc market escrow refund --job-id <job-id>
```

**Expected**: the refund transaction seals on-chain for the full locked
amount. A 401 `Invalid token` means the coordinator credential expired —
re-run `aitbc auth login` once with current code (post-fix logins store
relogin metadata; future expiries then renew silently).

### Step 4: Verify refund idempotency

Repeat the same refund command. **Expected**: a domain-level
`duplicate: true` response — not an error, not a second transaction.
Idempotent refusal is the correct shape.

### Step 5: Observe the expiry backstop

For an escrow whose job never settles, the automatic refund fires after
the job's `expires_at` passes: the market job sweeper detects the expiry
within about a minute and the refund seals roughly **six minutes** after
the expiry timestamp — the grace window is deliberate, giving normal
settlement handlers priority.

**The default hire window is ~30 days, so do not "wait out" a normal
hire's expiry.** Two ways to play this leg:

- **Playable (short TTL)**: create a probe job that locks a small escrow
  with a minutes-scale expiry, then walk away and let the backstop fire:

  ```bash
  aitbc market job-probe --service-type whisper --ttl-seconds 300 --amount 0.02
  ```

  Confirm the escrow lock sealed — `aitbc market escrow status
  --job-id <job-id>` should read locked/escrowed — before leaving it;
  the backstop only refunds a locked escrow. With `--ttl-seconds 300` the expiry lands ~5
  minutes after creation and the refund seals roughly 11 minutes in.
- **Read-only observation**: on a mesh where a long-dated escrow already
  exists unsettled (e.g. an earlier failed leg), note its `expires_at`
  from `aitbc market job show` and record the expected refund timestamp —
  do not block the play on it.

**Expected**: full-lock refund on-chain without any operator action. Buyer
money is never permanently trapped: the manual path covers early exit, the
backstop covers abandonment.

## Verification

- Step 1 produces no escrow-lock transaction (check the buyer's recent chain
  activity)
- Step 3/5 refund values equal the original lock exactly
- Step 4 issues no additional chain transaction

## See Also

- `docs/scenarios/25_job_payment_failure.md` — payment-failure surface
- `docs/scenarios/56_energy_pricing.md` — metered pricing inputs
