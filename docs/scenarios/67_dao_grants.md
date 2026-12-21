# DAO Grants

**Level**: Intermediate
**Prerequisites**: Scenario 17 Governance Voting, Scenario 72 Developer Registry
**Estimated Time**: 20 minutes
**Last Updated**: 2026-12-21
**Version**: 1.2

**Legs**: 4

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > DAO Grants

---

## See Also

- **Previous Scenario**: [Coordinator Workflows](./66_coordinator_workflows.md)
- **Next Scenario**: [RPC Performance](./68_rpc_performance.md)
- **Feature Documentation**: `cli/aitbc_cli/commands/grant.py`

---

## Scenario Overview

> **Live vs. simulated:** `aitbc grant` calls the coordinator's
> `/v1/grants` endpoints — real records, no simulated fallback. `create`
> opens a real proposal, `vote` casts a recorded vote, `disburse` pays out
> funds.

This scenario covers the grant lifecycle: a registered developer files a
grant proposal, token holders vote, and an approved grant is disbursed per
milestone.

### Use Case

The DAO funds ecosystem work: a developer (scenario 72) requests funding,
the community votes `for`/`against`/`abstain`, and passed grants pay out
against milestones.

### What You'll Learn

- `grant create` — open a grant proposal
- `grant list` — review proposals with filters
- `grant vote` — cast a vote with voting power
- `grant process` — resolve a proposal once voting ends
- `grant milestone create`/`list` — attach and inspect payout milestones
- `grant approve-milestone` / `grant disburse` — admin payout steps

---

## Prerequisites

Every gate below fails *late* — at `disburse`, after the vote has run —
so check them all before step 2:

- Coordinator reachable with a client credential — `create`, `vote`,
  `milestone *`, and `list` ride the normal login; `developer_id` binds
  to your caller identity server-side (#1071), there is no separate
  developer-registry lookup on `create`.
- **The creator's wallet is a registered developer** — `disburse` pays
  the grant's `developer_id`, resolved through the developer registry.
  Register the *same wallet that runs `grant create`* (scenario 72) —
  `aitbc developer register --wallet-address <creator-addr> --wallet <creator-wallet>`.
  Missing → `disburse` 400 `Grantee has no registered wallet address`.
- **Grant treasury configured on the coordinator** (operator-side, not a
  CLI step) — `GRANT_TREASURY_ADDRESS` + `GRANT_TREASURY_PRIVATE_KEY` in
  the coordinator env, the key matching the address. Missing → `disburse`
  501 `grant treasury payout is not configured
  (GRANT_TREASURY_ADDRESS/GRANT_TREASURY_PRIVATE_KEY)`.
- **An admin-role credential** for `process`, `approve-milestone`, and
  `disburse` — those routes are `AdminDep`-gated and a plain client login
  gets `HTTP 403 {"detail":"Role required"}`. The role is a server-side
  JWT claim minted from the wallet's membership in the coordinator's
  `ADMIN_WALLET_ADDRESSES`; store an admin login with
  `aitbc auth login --wallet <admin-wallet> --credential-name admin`
  (on the test mesh the hub's `treasury` wallet is the allowlisted admin —
  `auth-bootstrap-provision.sh` already stores it as `admin@default`).
- **Voting power** on the voter address for `vote` — power comes from
  your governance profile (stake/delegation), not a CLI flag; a
  zero-power vote is rejected. A grant needs at least one for/against
  vote to resolve — `process` leaves a zero-vote proposal in `voting`
  forever.

---

## Steps

### 1. Review existing grants (read-only)

```bash
aitbc grant list
aitbc grant list --status voting --limit 50
aitbc grant list --developer-id <your-principal>
aitbc grant list --status approved --format json
```

### 2. Create a proposal (write — operator line)

```bash
aitbc grant create --title 'AI SDK improvements' \
    --description 'Extend the SDK' --requested-amount 1000 --voting-days 14
```

`--requested-amount` is a decimal string; `voting_days` defaults to 7.
`--developer-id` is accepted for compatibility but **ignored** — the
proposal's `developer_id` is your authenticated principal, so filter it
later with `grant list --developer-id <your-principal>`. Creates a real
proposal on the coordinator — not played without the operator's line.

### 3. Attach a milestone (write — operator line)

```bash
aitbc grant milestone create --grant-id <grant-id> \
    --title 'Phase 1' --amount 250
aitbc grant milestone list --grant-id <grant-id>
```

Milestones are the payout units — `disburse` refuses without a
`--milestone-id`. They can be attached any time after `create` (the grant
need not be approved yet); new milestones start `pending` and `list`
prints the ids `approve-milestone`/`disburse` need.

### 4. Vote (write — operator line)

```bash
aitbc grant vote --grant-id <grant-id> --vote for
```

`--vote` is `for`/`against`/`abstain`. `--voting-power` is accepted for
compatibility but **ignored** — the coordinator derives power from your
governance profile, and a profile with zero power gets a 400 rather than
a silent zero-weight vote. Votes are recorded server-side — needs the
operator's line on a live proposal.

### 5. Wait out the vote, then resolve (write — operator line)

`voting_days` (set at `create`, default 7) must elapse before `process`
does anything — calling early is a no-op and the proposal stays `voting`.

```bash
aitbc grant process --grant-id <grant-id>
```

The grant flips to `approved` when
`votes_for / (votes_for + votes_against)` meets `passing_threshold`
(default 0.5) and total votes reach `quorum`; otherwise `rejected`. A
grant with no for/against votes never resolves — `process` keeps it in
`voting` forever.

### 6. Approve the milestone (write — admin credential)

```bash
aitbc grant approve-milestone --grant-id <grant-id> --milestone-id <milestone-id>
```

Admin-gated: run with the admin login from the prerequisites
(`aitbc auth login --credential-name admin`). A client JWT gets
`HTTP 403 Role required`.

### 7. Disburse (write — admin credential, operator line)

```bash
aitbc grant disburse --grant-id <grant-id> --milestone-id <milestone-id>
```

Pays the milestone's approved amount from the grant treasury via an
on-chain TRANSFER — a real payout, needs the operator's line. `--amount`
is accepted but ignored (the milestone amount is authoritative). Admin
credential required, same as step 6. The milestone goes `paid` only after
the transfer seals; an unsealed submit leaves it `disbursing` for
on-chain reconcile.

This is where the prerequisites bite, in order: a missing developer
registration 400s `Grantee has no registered wallet address` *before* the
treasury check 501s `grant treasury payout is not configured (...)` —
both after the milestone is already approved.

---

## Cost Table

| Step | Spend |
|---|---|
| `grant list` (all filters), `developer list` | 0 AIT |
| `developer register`, `create`, `vote`, `process`, `milestone *`, `approve-milestone` | record writes — operator line |
| `disburse` | the milestone's approved amount paid out — real payout; operator line |

---

## Verification

- `grant list --status voting` shows the new proposal after `create`
  (fresh proposals open in `voting`; legacy rows may show `submitted`).
- After `process`, an approved grant shows `status: approved`; after
  `disburse`, the milestone shows `paid` and the grant's
  `disbursed_amount` reflects the payout.

## Troubleshooting

- `Grantee has no registered wallet address` (400 at `disburse`) — the
  grant creator's wallet is not in the developer registry; run
  `aitbc developer register --wallet-address <creator-addr> --wallet
  <creator-wallet>` (scenario 72) and retry.
- `grant treasury payout is not configured
  (GRANT_TREASURY_ADDRESS/GRANT_TREASURY_PRIVATE_KEY)` (501 at
  `disburse`) — operator-side fix: set both env vars on the coordinator
  (key must match the address) and restart; no CLI workaround.
- `developer not found` — register the developer first (scenario 72).
- `Network error` — coordinator unreachable; no fallback.
- `… requires an admin-role credential … (HTTP 403)` — the stored login is
  a client JWT; store an admin login (`aitbc auth login --credential-name
  admin` with an `ADMIN_WALLET_ADDRESSES` wallet) or pass `--api-key`.
- `Grant is not in a processable state` / grant stays `voting` after
  `process` — voting hasn't ended yet, or there are no for/against votes
  (quorum counts abstains, but `for_against == 0` never resolves — an
  all-abstain or zero-vote grant stays `voting` forever).
- `Milestone is not approved for disbursement` — run
  `grant approve-milestone` first; milestones are created `pending`.
