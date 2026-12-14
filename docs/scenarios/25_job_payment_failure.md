# Job Submission with Payment Failure

**Level**: Intermediate
**Prerequisites**: [Scenario 24 Fire-and-Forget Task Error Logging](./24_task_error_logging.md)
**Estimated Time**: 15 minutes
**Last Updated**: 2026-11-15
**Version**: 1.4

**Legs**: 3

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Job Submission with Payment Failure

---

## See Also

- **Previous Scenario**: [Scenario 24 Fire-and-Forget Task Error Logging](./24_task_error_logging.md)
- **Next Scenario**: [Scenario 26 GPU Market N+1 Query Fix](./26_gpu_nplus1_query.md)
- **Feature Documentation**: [Coordinator API Reference](../../apps/coordinator-api/README.md)

---

## Scenario Overview

> **Operator play:** This scenario is an operator-driven validation of a production hardening item, not a bug-ticket reproduction. The A/B task ids in the text are change-log cross-references.

When a job is submitted with a payment the coordinator cannot settle — e.g. a currency outside `AITBC`/`ETH`/`USDT` — `POST /v1/jobs` rejects it with **422 at submit** and no job row is created. Drive this with `aitbc ai submit --payment … --currency INVALID_CURRENCY`.

> **Contract note (2026-09-15):** this scenario originally specified "queued with `payment_status=skipped`, job runs unpaid". That behavior was a freeloader hole — a priced job running without escrow means the provider burns GPU time unpaid — and is deliberately unreachable since the G4 dispatch gate (`_PAYMENT_DISPATCHABLE_STATES = {"escrowed"}`). The contract is now fail-fast: invalid currency ⇒ 422, nothing queued.

### Use Case

A client fat-fingers the currency. The submission is refused immediately with a clear error; no orphaned job or payment row.

### What You'll Learn

- How to submit an unpaid and a bad-currency job through `aitbc ai`
- How to inspect `payment_status` with `aitbc ai status`

---

## Prerequisites

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- A funded wallet (e.g. `customer-wallet`) and `aitbc auth login`

### Setup Required

- Coordinator API reachable (`aitbc config set --key coordinator_api_url --value http://127.0.0.1:8203` on the hub, or the public nginx path)

---

## Step-by-Step Workflow

Log in on the hub (do not scrape JWT secrets from env files):

```bash
# On the hub, with a funded customer wallet (coordinator API)
aitbc auth login --wallet customer-wallet --coordinator-url http://127.0.0.1:8203
```

### Step 1: Submit a job with an invalid payment currency

```bash
aitbc --output json ai submit \
  --prompt "B12 payment-failure probe" \
  --payment 1.0 \
  --currency INVALID_CURRENCY \
  --provider-address <provider-address> \
  --coordinator-url http://127.0.0.1:8203
```

`--provider-address` (or `--provider-agent-id`/`--offer-id`) is required for
paid submits — without it the CLI's own validation rejects the request before
it reaches the coordinator.

**Expected output:** HTTP 422 — the CLI reports the validation detail (`payment_currency must be one of: ['AITBC', 'ETH', 'USDT']`) as a server rejection, not a network error. No `job_id` is returned and nothing is queued.

### Step 2: Confirm nothing was queued

```bash
aitbc ai jobs --limit 5
```

**Expected output:** no job with the "B12 payment-failure probe" prompt exists — the invalid currency never created one.

### Step 3: Contrast with a clean unpaid job

```bash
aitbc --output json ai submit \
  --prompt "unpaid control job" \
  --coordinator-url http://127.0.0.1:8203
```

**Expected output:** `payment_status` `none` (or omitted), no payment id.

> **Contract note (2026-12-14, #4695 `S25-CURRENCY-DROP-DECISION-1`):** an
> unpaid job deliberately carries **no currency**. `JobCreate.payment_currency`
> always has a schema default, but the coordinator persists
> `payment_amount`/`payment_token`/`payment_status` only when an amount is
> committed (`JobService._apply_payment_terms`); an unpriced job settles
> nothing, so there is no currency to display. `aitbc ai jobs` therefore
> renders a blank payment cell for unpaid rows — that is the contract, not a
> rendering bug. When a payment is later attached (`POST /v1/payments` /
> `aitbc ai pay`), amount and token backfill onto the job row.

---

## Coordinator inflight cap (429)

When the coordinator enforces `COORDINATOR_MAX_INFLIGHT_JOBS_PER_CLIENT`
(default **50** in `coordinator-api` job submission — resource-exhaustion policy #1948),
`POST /v1/jobs` refuses additional submits once the caller already holds that
many jobs in `QUEUED` or `RUNNING`. The API returns **HTTP 429** with detail
`client already holds N queued or running jobs (limit …)` (#1948 resource
exhaustion policy; serialized cap check #2001).

**Read-only refusal play (customer node):** on `node0` or via the hub nginx
gateway, authenticate with `aitbc auth login`, list active jobs with
`aitbc ai jobs`, and submit unpaid probe jobs until the CLI surfaces 429 (or
note the configured cap without filling the queue). Do **not** intentionally
saturate production queues without operator approval.

Full step-by-step coverage: [Scenario 89 — Coordinator Inflight Cap](./89_coordinator_inflight_cap.md).

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Submit jobs with `aitbc ai submit`, including `--currency` overrides
- Confirm unpayable submissions fail fast (422) without orphaning a job
- List and inspect jobs with `aitbc ai jobs` / `status`

---

## Validation

The submit is refused at validation time (422 before any job row exists —
the 15 Sep contract), so there is no payment-creation log line to grep.
Confirm the refusal instead:

```bash
# The CLI surfaces the 422 and returns no job_id; verify nothing queued:
aitbc ai jobs --limit 5
```

---

## Related Resources

- [Coordinator API Reference](../../apps/coordinator-api/README.md)
- [Scenario 89 — Coordinator inflight cap](./89_coordinator_inflight_cap.md)
- [Next Scenario: GPU Market N+1 Query Fix](./26_gpu_nplus1_query.md)

---

*Last updated: 2026-11-15*
*Version: 1.4*
