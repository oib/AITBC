# Smart Contracts (EVM reference)

**Last Updated:** 2026-12-22
**Governance doc set:** [README](README.md) · [Architecture](01-ARCHITECTURE.md) · [API](04-API_ENDPOINTS.md) · [CLI](05-CLI_COMMANDS.md)

## Navigation

| Live operations | Reference / tests |
|-----------------|-------------------|
| [Governance architecture](01-ARCHITECTURE.md) — service, chain RPC, advisory votes (V-7) | [Foundry project README](../../contracts/governance/README.md) — full contract set |
| [Feature index § Governance](../features/4-governance.md) | This document — `AITBCGovernanceToken` + `AITBCVoting` mechanics |
| [Scenario 17: Governance voting](../scenarios/17_governance_voting.md) — CLI replay | [Testing](07-TESTING.md) — Python service tests |
| [OpenClaw / DAO design](../blockchain/governance/openclaw-dao-governance.md) | `forge test` under `contracts/governance/` |

## Live fleet vs this document

> **Reference design — not the live Python chain governance path.**

The Solidity contracts in `contracts/governance/` are exercised by Foundry tests and
document an EVM-shaped voting model. They are **not** deployed or executed by the
2026 fleet Python chain. Operating governance is:

- **Governance service** (`apps/governance/`, port **8105**, `/v1/governance/*`) —
  proposals, votes, delegation, and execution logging in SQLite/PostgreSQL; voting
  power is derived **server-side** from the voter's on-chain balance/stake snapshot
  (a caller-supplied `voting_power` field is overwritten and ignored).
- **Blockchain node** — `/rpc/v1/governance/*` (X-API-Key gated) submits
  `GOVERNANCE_PROPOSE`, `GOVERNANCE_VOTE`, and `GOVERNANCE_EXECUTE` transactions.
  `GOVERNANCE_EXECUTE` is accepted only from addresses listed in the
  `governance_executors` chain parameter. Votes are **advisory** (V-7): tallies do not
  bind execution.
- **CLI** — `aitbc governance` talks to the service; staking uses `aitbc stake` /
  `aitbc wallet stake`, not the governance group (see [05-CLI_COMMANDS.md](05-CLI_COMMANDS.md)).

Mechanics below — 30-day stake lock, **2× voting multiplier**, 10% quorum,
1-day execution delay, creator-only execution in the sample voting contract — are
**contract-design content**. They are **not** enforced by the running system (no 2×
multiplier on the live path; execution is executor-gated, not token-quorum-gated).

The Foundry tree also ships additional reference contracts (`AgentDAO`, `GPUStaking`,
`GovernanceAgentWallet`, …). See
[contracts/governance/README.md](../../contracts/governance/README.md) for the full
table and build instructions.

## Overview

This page documents the two foundational governance contracts used in early design
and tests:

- **AITBCGovernanceToken** — ERC-20 with staking-weighted voting power.
- **AITBCVoting** — proposal lifecycle, token-weighted votes, quorum, and delayed
  execution.

Sources: `contracts/governance/src/AITBCGovernanceToken.sol`,
`contracts/governance/src/AITBCVoting.sol`.

## AITBCGovernanceToken

### Description

ERC-20 token with staking for enhanced voting power. Staked balances use a 2×
voting power multiplier in this reference contract.

### Features

- **Token supply:** 1,000,000,000 GOV tokens (design constant)
- **Decimals:** 18
- **Staking:** minimum 30-day lock period
- **Voting power multiplier:** 2× for staked tokens
- **Automatic recalculation:** voting power updates on transfers

### Key functions

#### `stake(amount, lockPeriod)`

Stake tokens for enhanced voting power.

**Parameters:**

- `amount` (`uint256`): tokens to stake
- `lockPeriod` (`uint256`): lock duration in seconds (minimum 30 days)

**Requirements:**

- sufficient balance
- `lockPeriod` ≥ 30 days
- no other active stake for the address

**Events:** `TokensStaked`, `VotingPowerUpdated`

#### `unstake(amount)`

Unstake after the lock expires.

**Requirements:** sufficient staked balance; lock ended.

**Events:** `TokensUnstaked`, `VotingPowerUpdated`

#### `getVotingPower(address)`

Returns total voting power (balance + staked × 2).

### State variables (reference)

| Variable | Type | Description |
|----------|------|-------------|
| `stakedTokens` | `mapping(address → uint256)` | Staked amounts |
| `votingPower` | `mapping(address → uint256)` | Cached power |
| `stakeLockEnd` | `mapping(address → uint256)` | Lock end timestamps |
| `MIN_LOCK_PERIOD` | `uint256` | 30 days |
| `STAKING_MULTIPLIER` | `uint256` | 2 |

### Test coverage

`contracts/governance/test/AITBCGovernanceToken.t.sol` — seven tests (initial state,
stake/unstake, lock rules, power calculation).

## AITBCVoting

### Description

Proposal creation, voting, quorum (10% of supply), and execution after a one-day
delay.

### Features

- Configurable voting periods (1–30 days)
- Token-weighted votes via `AITBCGovernanceToken.getVotingPower`
- Quorum: 10% of total supply
- Execution delay: 1 day after voting ends
- Proposal types: `parameter_change`, `spending`, `contract_upgrade`, `emergency`, `other`

### Key functions

#### `createProposal(type, title, description, value, votingPeriod)`

Creates a proposal; returns `bytes32` proposal id.

**Requirements:** voting period between 1 and 30 days.

**Events:** `ProposalCreated`

#### `vote(proposalId, support)`

Casts a yes/no vote weighted by voting power.

**Requirements:** active proposal, inside voting window, no prior vote, power > 0.

**Events:** `VoteCast`

#### `executeProposal(proposalId)`

Executes a passed proposal after the delay.

**Requirements:** voting ended, delay elapsed, quorum met, yes > no.

**Events:** `ProposalExecuted`

#### `getProposal(proposalId)` / `hasVotedOn(voter, proposalId)`

Read proposal state and vote status.

### State variables (reference)

| Variable | Type | Description |
|----------|------|-------------|
| `proposals` | `mapping(bytes32 → Proposal)` | Stored proposals |
| `hasVoted` | `mapping(bytes32 → mapping(address → bool))` | Vote flags |
| `governanceToken` | `AITBCGovernanceToken` | Token reference |
| `QUORUM_PERCENTAGE` | `uint256` | 10% |
| `EXECUTION_DELAY` | `uint256` | 1 day |
| `MIN_VOTING_PERIOD` / `MAX_VOTING_PERIOD` | `uint256` | 1–30 days |

### Proposal struct

```solidity
struct Proposal {
    bytes32 id;
    address proposer;
    string proposalType;
    string title;
    string description;
    bytes value;
    ProposalStatus status;
    uint256 votingStart;
    uint256 votingEnd;
    uint256 quorumRequired;
    uint256 yesVotes;
    uint256 noVotes;
}
```

`ProposalStatus`: Draft, Active, Passed, Rejected, Executed.

### Test coverage

`contracts/governance/test/AITBCVoting.t.sol` — seven tests (create/vote/execute paths
and guard rails).

## Testing

From a checkout with Foundry and populated `lib/` submodules:

```bash
cd contracts/governance
forge test
```

CI runs this suite via the repository workflows (see
[docs/ci-cd/README.md](../ci-cd/README.md)). Example historical output showed
**14/14** passing across the two test contracts; run `forge test` locally for current
gas and status.

Service-level governance tests live under `apps/governance/` and are described in
[07-TESTING.md](07-TESTING.md).

## Deployment (EVM only)

> Applies only if these contracts are deployed to an EVM chain. The live AITBC Python
> chain does not require this step for governance to operate.

**Prerequisites:** Foundry, OpenZeppelin via `lib/` submodules, RPC endpoint and key
material outside the repo.

1. `forge build`
2. Deploy `AITBCGovernanceToken` (`forge create …`)
3. Deploy `AITBCVoting` with the token address as constructor arg
4. Verify with `cast call` on `totalSupply()` and `governanceToken()`

Never commit keys or RPC secrets to the repository.

## Gas and security (reference contracts)

- Packed structs and indexed events for cheaper reads/filters
- Solidity ^0.8 overflow checks
- Reference `AITBCVoting` uses simplified execution authority (proposer-centric in
  v0.4.12 docs) — unlike the fleet's `governance_executors` gate
- Timestamps use block time with explicit delays to reduce manipulation surface

For production governance operations on the fleet, start with
[01-ARCHITECTURE.md](01-ARCHITECTURE.md) and [10-SECURITY.md](10-SECURITY.md).
