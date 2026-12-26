# Governance Voting

**Level**: Beginner
**Status**: ✅ **Exercised on bc-2 (28 Oct)** — `GOVERNANCE_PROPOSE` @8708 `0xee997ce3…282c`, `GOVERNANCE_VOTE` @8716 `0xdfe148c9…dcd6`, `GOVERNANCE_EXECUTE` @9278 (executor `0xD9CC189c`, `governance_sweep_marker=bc-2-live-exercise` applied). **Magnitude legs descoped 21 Nov 2026** (operator ruling, decision card 4A) — see the Step 5 note
**Prerequisites**: [Scenario 16 Agent Registration](./16_agent_registration.md)
**Estimated Time**: 20 minutes
**Last Updated**: 2026-12-26
**Version**: 1.5

**Legs**: 13

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Governance Voting

---

## See Also

- **Previous Scenario**: [Scenario 16 Agent Registration](./16_agent_registration.md)
- **Next Scenario**: [Scenario 18 Analytics Collection](./18_analytics_collection.md)
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Feature Documentation**: [Governance Reference](../governance/README.md)

---

## Scenario Overview

This scenario demonstrates two real CLI surfaces:

- `aitbc governance` — talks to the **governance service** on port 8105 (`propose`, `vote`, `close`, `execute`, `list`, `get`, `status`). This is the canonical group.
- `aitbc operations governance` — talks to **blockchain RPC** `/rpc/governance/*` for a wallet-signed path. The `aitbc operations` group is **deprecated and hidden** from `aitbc --help`; it is kept here only for `delegate`, which has no `aitbc governance` equivalent (`voting-power`, `stake`, and `unstake` are canonical under `aitbc governance` since #4759, and on-chain staking has `aitbc stake`).

Live two-node validation so far has proven `aitbc governance status`. Propose/vote/execute against the service are live: `--wallet <name>` makes the CLI sign the `GOVERNANCE_*` transaction with your own key and the service verifies and relays it to the chain (client-signed submission, GAP-50). Every governance write is caller-signed (#1091): without `--wallet` the service answers `403 caller signature required` — there is no service-side proposer-key fallback anymore. Execution of a passed parameter-change proposal into a running service is still the open P1.7 piece (see [DESIGN_CYCLE.md](../DESIGN_CYCLE.md)). Two CLI gaps surfaced by the bc-2 live sweep (28 Oct) are flagged inline at Steps 1 and 3.

> **Write auth and placement (#2411):** mutating `/v1/governance/*` routes require the service API key (`X-Api-Key`). The CLI resolves it in order: `--api-key` flag → `GOVERNANCE_API_KEY` env → `/etc/aitbc/aitbc-governance.env` on the local node (the same file the service unit reads) → configured generic `api_key`. A `401` names the expected credential (`Missing`/`Invalid GOVERNANCE_API_KEY`); `aitbc config check-keys` reports `GOVERNANCE_API_KEY` as a required key, sourced from the same env file. On-chain submission (`GOVERNANCE_ENABLE_ONCHAIN_SUBMISSION=true`) is enabled **only on the hub** — a customer node's local `:8105` records service-side state but seals no `GOVERNANCE_*` transactions, so `tx_hash`/`block_height` fields stay empty there; run write legs that must seal on the hub.

### Use Case

A network participant wants to propose a parameter change (e.g., adjusting the block gas limit), gather votes from stakeholders during the voting period, and execute the proposal once it passes.

> **Votes are advisory (V-7).** The tally informs execution but does not decide
> it: `GOVERNANCE_EXECUTE` is an administrative action gated only by the
> `governance_executors` chain parameter — an executor may execute an unpopular
> proposal or decline a passed one.

### What You'll Learn

- How to inspect the live governance service with `aitbc governance status`
- How to propose, vote, and execute through `aitbc governance` (canonical service path)
- How to check and create service-recorded voting power via `aitbc governance voting-power` / `stake` / `unstake` (#4759)
- How to delegate voting power via the deprecated `aitbc operations governance` RPC path (no canonical equivalent; `aitbc stake` covers on-chain staking)
- How to execute a passed proposal

### Live operator setup

On the live two-node deployment, generate and store a client JWT, set the governance service URL, and ensure `GOVERNANCE_REQUIRE_EXECUTION_TIMELOCK` is not disabled in production. See CLI live setup documentation.

---

## Prerequisites

### Knowledge Required

- Basic familiarity with the `aitbc` CLI (see [Scenario 01 Wallet Basics](./01_wallet_basics.md))
- A wallet created in the AITBC keystore (see [Scenario 01](./01_wallet_basics.md))

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`

### Setup Required

- A running blockchain node reachable at `http://localhost:8202` (RPC)
- A wallet JSON file in `~/.aitbc/wallets/<wallet_name>.json`
- The governance service reachable at `http://localhost:8105`

---

## Step-by-Step Workflow

### Step 0: Check the governance service

```bash
aitbc governance status
aitbc governance list
```

**Expected output:** an operational summary from port 8105 (live on the hub). An empty proposal list is fine.

### Step 1: Create a Governance Proposal

Create a new proposal via the governance service. `aitbc governance propose` takes a title, description, and a proposer profile ID; the service assigns the proposal ID. Propose is caller-signed — `--wallet` is required (a bare invocation is refused `403 caller signature required`), and `--proposer-id`/`--proposer-address` must be the **signing wallet's address**, not a wallet name: the service binds both identity fields to the signing address and answers `403 ... does not match the signing address` on a mismatch (#4891). With `--wallet` the CLI fills them from the signer, so pass the wallet's address for `--proposer-id` and either omit `--proposer-address` or set it to the same address. The category defaults to `general`. The voting window is governed by the service's `voting_period_blocks` (read live from `/v1/governance/status`): the client-signed `GOVERNANCE_PROPOSE` payload seals `voting_ends_block = start_height + voting_period_blocks`, matching what the service stores and enforces (#770). `--voting-days` is only a wall-clock override for the service's `voting_ends` timestamp — it does not change the sealed block window. Proposals sealed before this fix carry `voting_ends_block = start + voting_days × 43200` (a 2 s-block assumption); the chain treats the sealed value as informational and the service's stored value governs execution, so they remain valid as-is.

```bash
aitbc governance propose \
    --title "Increase Block Gas Limit to 30M" \
    --description "Proposal to raise the block gas limit from 15M to 30M to support higher throughput" \
    --type "parameter_change" \
    --category "parameter_change" \
    --proposer-id 0xabc123... \
    --proposer-address 0xabc123... \
    --wallet mywallet \
    --voting-days 7
```

`--wallet mywallet` (add `--password` if the wallet is encrypted) makes the CLI sign the `GOVERNANCE_PROPOSE` tx with that wallet and the service relays it — the returned record then carries a `tx_hash`, `block_height`, and `voting_ends_block`. `--proposer-address` is optional in that mode; it must match the wallet's address if given.

> **`execution_payload` mechanics (v13+):** a `GOVERNANCE_PROPOSE` must
> carry an `execution_payload` object or the node refuses it at mempool
> admission (HTTP 400). `aitbc governance propose` sends it two ways: the
> service record (`execution_payload` body field) and, with `--wallet`,
> inside the signed tx — both carry the same resolved dict. The payload
> defaults to `--params`; `--execution-payload` overrides it, and for any
> non-`parameter_change` type the CLI stamps `"action": <type>` so the
> chain does not read the missing action as a `parameter_change` (which
> the apply step rejects for missing `"value"`). A `parameter_change`
> EXECUTE needs the chain schema —
> `{"action":"parameter_change","parameter":...,"value":...}` — pass it
> via `--execution-payload`; the CLI warns at propose time when the
> `value` key is absent. See
> [v1-v9 waivers](../decisions/v1-v9-live-exercise-waivers.md) for the
> original sweep note (`prop_76855f71`).

**Expected output** (the returned `proposal_id` is used by all later steps):

```
Proposal ID          prop-001
Title                Increase Block Gas Limit to 30M
Category             parameter_change
Type                 parameter_change
Voting Starts        2026-06-25T10:00:00Z
Voting Ends          2026-07-02T10:00:00Z
Status               active
```

### Step 2: Retrieve Proposal Details

Check the current state of a proposal, including vote tallies and status.

```bash
aitbc governance get --proposal-id prop-001
```

**Expected output:**

```
Proposal ID          prop-001
Title                Increase Block Gas Limit to 30M
Description          Proposal to raise the block gas limit from 15M to 30M...
Category             parameter_change
Status               active
Voting Starts        2026-06-25T10:00:00Z
Voting Ends          2026-07-02T10:00:00Z
Votes For            0
Votes Against        0
Votes Abstain        0
Total Voting Power   0
```

### Step 3: Cast a Vote

Vote on a proposal through the governance service. The `--vote` option accepts `for`, `against`, or `abstain`. Votes are caller-signed — `--wallet` is required (a bare invocation is refused `403 caller signature required`) — and `--voter-id` must be the **signing wallet's address**, not the wallet name: the service binds `voter_id` to the signing address and answers `403 voter_id does not match the signing address` on a mismatch (#4879). With `--wallet` the CLI fills `voter_id`/`voter_address` from the signer, so pass the wallet's address as `--voter-id` and either omit `--voter-address` or set it to the same address (a different value is refused client-side).

```bash
# Vote in favor of the proposal — the --wallet address is 0xabc123...
aitbc governance vote \
    --proposal-id prop-001 \
    --voter-id 0xabc123... \
    --vote for \
    --wallet mywallet \
    --reason "Higher gas limit improves throughput for AI workloads"
```

With `--wallet mywallet` the vote is wallet-signed and relayed on-chain as `GOVERNANCE_VOTE`; the payload's `voting_power` is the voter's real on-chain balance snapshot and the service rejects a payload whose power does not match the chain.

> **Known limitation (bc-2 live sweep, 28 Oct):** the on-chain vote
> field is `vote_type` (the `--wallet` path emits it correctly). A
> hand-crafted `GOVERNANCE_VOTE` payload using `vote` instead passes
> mempool admission, is drained by the proposer, and is skipped — it
> never seals, and no error reaches the submitter (only a proposer
> warning log). A direct `aitbc transactions send --type
> GOVERNANCE_VOTE --amount 0` is also refused client-side (`Amount
> must be positive`) — the generic send path allows `--amount 0` only
> for the zero-value type set (`MESSAGE`, `GOVERNANCE_EXECUTE`,
> `GPU_REGISTER`, `GPU_ALLOCATE`, `GPU_MARKET`) — so a custom signer
> is the current workaround for self-built `GOVERNANCE_*` records.

**Expected output:**

```
Vote 'for' cast for proposal prop-001

Proposal ID       prop-001
Voter ID          0xabc123...
Voter Address     0xabc123...
Vote Type         for
Reason            Higher gas limit improves throughput for AI workloads
Status            accepted
```

```bash
# Vote against the proposal with a different voter (address 0xdef456...)
aitbc governance vote \
    --proposal-id prop-001 \
    --voter-id 0xdef456... \
    --vote against \
    --wallet otherwallet \
    --reason "Concerned about state bloat"
```

### Step 4: Check Voting Power

Query the voting power for a specific address before casting a vote. `aitbc governance voting-power` reads the governance service's recorded power — the same number the service tally applies (#4759):

```bash
aitbc governance voting-power --address 0xabc123def456...
```

**Expected output:**

```
Address             0xabc123def456...
Voting Power        1500
Delegated Power     0
Staked Tokens       1500
Lock Period Days    60
```

> **What this number is (#2411, #4759):** `governance voting-power` reads the governance service's own `GovernanceToken`/`token_stakes` tables — service-recorded balances, `governance stake` rows, and delegations, capped by the address's current on-chain balance (#3062). It does **not** see on-chain `aitbc stake` locks: the service tally derives power only from its own records, so this endpoint stays `0` after a real `aitbc stake` alone. Treat a nonzero reading here as evidence of service-side records — which is exactly what `governance vote` counts.

### Step 5: Stake Tokens for Enhanced Voting Power

There are two different "stakes" — pick the one the tally reads:

> ⚠ **Do not confuse the unstake paths.** `aitbc governance unstake` ends the
> *service-side* backing that feeds the vote tally; `aitbc unstake` releases
> an *on-chain* `STAKE_LOCK`. In Game 3 a mistaken `governance unstake`
> drained the backing stake behind an in-flight proposal and zeroed its
> service-recorded voting power mid-leg. Before any unstake, check which
> stake you actually hold: `aitbc governance voting-power --address …`
> (service-side) vs `aitbc wallet staking-info` (on-chain).

- **`aitbc governance stake`** records a service-side `token_stakes` row — this is what `calculate_voting_power` (and therefore `governance vote` tallies and quorum) counts, capped by the wallet's on-chain balance. Wallet-signed; `--address` defaults to the `--wallet` address. `aitbc governance unstake [--stake-id …]` ends the backing early; otherwise the lock lapses on its own.
- **`aitbc stake`** locks AIT on-chain (`STAKE_LOCK`) — it does **not** feed the service tally by itself.

```bash
aitbc governance stake --wallet <wallet> --amount 4000 --days 30
aitbc governance voting-power --address <wallet-address>   # verify power before voting
```

For a real on-chain lock instead (canonical for actual fund staking):

```bash
aitbc stake --amount 2 --duration 90 --wallet-name <wallet>
```

**Expected output (service stake):** the service's stake record — `stake_id`, `amount_staked`, `unstakes_at`, and the address's recomputed `voting_power`. **Expected output (on-chain stake):** a queued `STAKE_LOCK` transaction hash; the stake lands when the transaction seals into a block. `aitbc wallet staking-info` shows it as active once confirmed.

> **Descoped magnitude legs (operator ruling, 21 Nov 2026 — decision
> card 4A):** the scenario's AIT-scale magnitudes — the original
> 2000-AIT `aitbc stake` probe and the 1000-unit
> `operations governance delegate` amount in Step 6 — exceed every
> fleet wallet balance and are infeasible without a treasury top-up,
> so both are descoped. What stands as evidence is the doc-scaled
> `--amount 2` stake leg plus the governance legs already exercised:
> the bc-2 live sweep (`GOVERNANCE_PROPOSE`/`VOTE`/`EXECUTE` sealed,
> see the Status line) and the 20 Nov read-only pass
> (`governance status`/`list` — the swept proposal is `executed`, so
> no open close/execute leg remains).

### Step 6: Delegate Voting Power

> **Deprecated group:** this step still uses `aitbc operations governance` — `delegate` is the one power-management route with no `aitbc governance` equivalent (#4759 added `stake`/`unstake`/`voting-power` only).

Delegate your voting power to another address if you prefer not to vote directly.

```bash
aitbc operations governance delegate \
    --delegator 0xabc123def456... \
    --delegate 0xdelegate789... \
    --amount 1000
```

> `--amount` here is integer service-side token units on the deprecated `operations` path — not AIT decimals.

**Expected output:**

```
Delegated 1000 voting power from 0xabc123def456... to 0xdelegate789...

Delegator Address   0xabc123def456...
Delegate Address    0xdelegate789...
Amount              1000
Status              delegated
```

### Step 7: Close the Proposal and Tally Votes

Close the proposal so it transitions to `succeeded` or `defeated`. Before `voting_ends` an early close succeeds only when quorum and approval are met **and** the outcome is mathematically irreversible (#3063): even if every still-uncommitted unit of stake-backed power voted against, approval would still clear the threshold. Otherwise the service refuses with `Voting still open ... not mathematically irreversible — close after voting_ends`. Once the voting period has ended, quorum plus approval yields `succeeded`; anything else yields `defeated`. `close` is a caller-signed write — `--wallet` is required (the service answers a bare `403 caller signature required` without it, #1178):

```bash
aitbc governance close --proposal-id prop-001 --wallet mywallet
```

**Expected output:**

```
Proposal closed: prop-001

Proposal ID         prop-001
Status              succeeded
Yes Votes           1000
No Votes            500
Abstain Votes       100
```

> **Default game path — execute is not part of close:** a timer proposal
> played on a game round is propose → vote → close with a service-only
> record — `tx_hash` null on the close is acceptable evidence when on-chain
> submission is disabled (the default). Game 3 closed its timer proposal
> exactly this way (`prop_ea74dc6d`, succeeded 25 Dec 2026); the on-chain
> execute leg was proved separately on a *new* proposal (annex below), since
> an already-sealed service-only proposal cannot be retro-sealed on-chain.

### Step 8: Execute a Passed Proposal

Execute a proposal when its `execution_payload` is ready — the apply
path checks the executor-allowlist + the payload match only; the
voting window is **not** an execute gate (an executor may execute an
unpopular or still-open proposal — record note at Step 3).

```bash
aitbc governance execute --proposal-id prop-001 --wallet mywallet
```

`execute` is also caller-signed — `--wallet` is required (bare invocations get `403 caller signature required`). The CLI signs a `GOVERNANCE_EXECUTE` tx and the service relays it on-chain; the executor address must be in the chain's governance-executor allowlist (consensus-enforced). `--executor-address` still works as before.

The service waits for the chain to confirm the EXECUTE tx before reporting `executed` (up to `execute_confirm_timeout_seconds`, default 25s). A chain-rejected EXECUTE surfaces its reason as a 400 and leaves the proposal `succeeded` (retryable); an EXECUTE still pending at the timeout also reverts to `succeeded` with the tx hash recorded — the reconcile probe stamps `executed` if the tx seals later.

> **Executor custody — pub-fleet historical vs sandbox:** on the *public
> fleet* (bc-2 live sweep, 28 Oct) `GOVERNANCE_EXECUTE` is authority-gated
> and no `governance_executors` key exists in any fleet store; proposals
> seal but cannot execute there — custody resolves at the post-reset chain.
> This is a **pub-fleet custody fact, not a product limitation**: the
> sandbox meshes carry `authority` in their genesis `governance_executors`,
> and the execute path was exercised end-to-end there on 26 Dec 2026
> (Game 3 replay — `governance execute --wallet authority`, `GOVERNANCE_EXECUTE`
> sealed; see the annex below). On a sandbox, "cannot execute" almost always
> means the signing wallet is not in the executor allowlist — not this note.
>
> **Submission mechanics (from the live sweep):** `payload.executor`
> is admission-required — the *field*, not just the signature (a
> correctly-signed body without the field is refused). And sign the
> **enriched** payload dict: the request model injects `to`/`amount`
> before signature verification, so a signature over the bare body
> fails verify — assemble the full payload first, then canonical-sign.

**Expected output:**

```
Executed proposal prop-001

Proposal ID         prop-001
Status              executed
Execution Result    success
Transaction Hash    0xexec123...
```

---

## Code Examples Using Agent SDK

### Example 1: Agent Participates in Governance via CLI Subprocess

The `aitbc_agent` SDK does not expose a direct governance API, but agents can participate in governance by invoking the real `aitbc` CLI through subprocess calls. This approach keeps the agent aligned with the canonical CLI command surface.

```python
import asyncio
import subprocess
import json
from aitbc_agent import Agent, AgentCapabilities

async def main():
    agent = Agent.create(
        name="Governance Agent",
        agent_type="processing",
        capabilities={"compute_type": "processing", "max_concurrent_jobs": 1},
    )

    # Register the agent first
    await agent.register()

    # Create a governance proposal via the real aitbc CLI (service assigns the ID)
    result = subprocess.run(
        [
            "aitbc", "governance", "propose",
            "--title", "Reduce Transaction Fee to 0.001 AIT",
            "--description", "Lower fees to encourage microtransactions",
            "--type", "parameter_change",
            # --proposer-id must be the --wallet signing address, not a name (#4891)
            "--proposer-id", "0xabc123...",
            "--wallet", "mywallet",
            "--voting-days", "5",
            "--format", "json",
        ],
        capture_output=True, text=True,
    )
    print("Proposal created:", result.stdout)
    proposal_id = json.loads(result.stdout)["proposal_id"]

    # Cast a vote via the real aitbc CLI
    vote_result = subprocess.run(
        [
            "aitbc", "governance", "vote",
            "--proposal-id", proposal_id,
            # --voter-id must be the --wallet signing address, not a name (#4879)
            "--voter-id", "0xabc123...",
            "--vote", "for",
            "--wallet", "mywallet",
            "--reason", "Lower fees benefit AI microtransactions",
            "--format", "json",
        ],
        capture_output=True, text=True,
    )
    print("Vote cast:", vote_result.stdout)

asyncio.run(main())
```

### Example 2: Monitor Proposal Status

An agent can poll proposal status to decide when to execute a passed proposal.

```python
import subprocess
import json
import time

def get_proposal_status(proposal_id: str) -> dict:
    """Fetch proposal details via the real aitbc CLI."""
    result = subprocess.run(
        [
            "aitbc", "governance", "get",
            "--proposal-id", proposal_id, "--format", "json",
        ],
        capture_output=True, text=True,
    )
    if result.returncode == 0 and result.stdout.strip():
        return json.loads(result.stdout)
    return {}

def wait_for_proposal_pass(proposal_id: str, timeout: int = 300) -> bool:
    """Poll until the proposal status is 'passed' or timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        proposal = get_proposal_status(proposal_id)
        status = proposal.get("status", "unknown")
        print(f"Proposal {proposal_id} status: {status}")
        if status == "passed":
            return True
        if status in ("rejected", "failed"):
            return False
        time.sleep(10)
    return False

# Usage
if wait_for_proposal_pass("prop-002"):
    subprocess.run(["aitbc", "governance", "execute", "--proposal-id", "prop-002"])
    print("Proposal executed!")
```

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 9: Show a proposal

Prints one proposal's sealed on-chain record — a read-only chain RPC lookup, so no `--wallet` is needed. A service-recorded-but-unsealed proposal (its signed `GOVERNANCE_PROPOSE` never sealed — e.g. a relay failure) answers a definitive `HTTP 404 — No sealed GOVERNANCE_PROPOSE`; use `aitbc governance get` for the service-side record instead.

```bash
aitbc governance proposal show --proposal-id 1
```

### Step 10: Aggregate votes

Aggregates votes on a proposal across chains. Caller-signed like `close` — `--wallet` is required (the wallet must be able to sign for the caller; `403 caller signature required` without it, #1178):

```bash
aitbc governance aggregate-votes --proposal-id 1 --wallet mywallet
```

### Step 11: Propagate a proposal

Pushes a proposal to target chains for local voting. Caller-signed — `--wallet` is required and must be the proposal's `proposer_address` (service-enforced, #1178):

Cost: 0 units — replication only.

```bash
aitbc governance propagate --proposal-id 1 --target-chains ait-sidechain --wallet mywallet
```

### Step 12: Execute a cross-chain proposal

`aitbc governance execute-cross-chain --proposal-id 1 --wallet mywallet` executes a passed proposal on target chains — irreversible governance execution. Like `propagate`, the signing wallet must be the proposal's `proposer_address` (service-enforced, #1178).

---

---

## Annex A: on-chain execute replay on a sandbox hub (Game 3, 26 Dec 2026)

The default scenario path is service-only (no `GOVERNANCE_*` transactions
seal). To prove the on-chain execute path on a sandbox mesh, run a **new**
proposal cycle with on-chain submission enabled on the hub — an existing
service-only proposal cannot be retro-sealed, so do not reuse one.

**Sandbox prerequisites:**

- The hub wallet `authority` is in genesis `governance_executors` on the
  sandbox meshes — execute signs with `--wallet authority`.
- **SQLite schema drift on long-lived meshes:** a governance database
  created before the current schema may lack the `execution_claimed_at` and
  `voting_ended_height` columns (#3247 drift — alembic migration does not
  run automatically on the sandbox governance service). Symptom: propose or
  close fails with sqlite `OperationalError: no such column`. Fix once per
  mesh before proposing: `ALTER TABLE` the two columns in manually and stamp
  `alembic_version` to the current revision (Game 3 evidence:
  `governance-migrate.log` in `scenarios/evidence/17/replay-onchain-20261226/`).

**Procedure** (verbatim from the 26 Dec replay, `runs/2026-12-26-s17-governance-replay-test.md`):

1. On the hub only, edit `/etc/aitbc/aitbc-governance.env` (back it up first):
   - `GOVERNANCE_ENABLE_ONCHAIN_SUBMISSION=true`
   - short replay window, e.g. `GOVERNANCE_VOTING_PERIOD_BLOCKS=10`, `GOVERNANCE_TIMELOCK_BLOCKS=2`
   The coordinator-api env needs **no** on-chain keys — the coordinator does
   not seal `GOVERNANCE_*`.
2. Restart `aitbc-governance.service` on the hub only.
3. Run a **new** cycle: `governance propose` → `vote` → `close` →
   `governance execute --wallet authority`. With the shortened window the
   full cycle fits in minutes; execute seals a `GOVERNANCE_EXECUTE` transaction
   and the proposal reaches status `executed`.
4. **Restore the env** (submission back to `false`, production voting/timelock
   values) and restart the service again — the replay configuration must not
   outlive the replay.

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Inspect the live governance service with `aitbc governance status` / `list`
- Create proposals and cast votes with `aitbc governance propose` / `vote` (canonical service path)
- Delegate voting power via the deprecated `aitbc operations governance` RPC path (`aitbc stake` covers on-chain staking)
- Execute a passed proposal

---

## Validation

Verify that the governance workflow completed successfully:

```bash
aitbc governance status
aitbc governance list
aitbc governance get --proposal-id prop-001
```

---

## Related Resources

- [Governance Documentation](../governance/README.md)
- [Agent SDK Quick Start](../agent-sdk/QUICK_START_GUIDE.md)
- [Next Scenario: Analytics Collection](./18_analytics_collection.md)

---

*Last updated: 2026-12-26*
*Version: 1.5 — Game 3 additions: service-only close documented as the default game path; Annex A on-chain execute replay (hub env, short windows, `--wallet authority`, env restore, new-proposal rule, SQLite drift note); Step 8 executor note reframed pub-fleet vs sandbox; unstake-path confusion warning. v1.4: magnitude legs descoped per operator ruling 21 Nov 2026 (decision card 4A).*
