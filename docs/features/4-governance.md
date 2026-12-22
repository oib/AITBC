# Governance

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 4. Governance

### Proposals

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Proposal | Create a governance proposal — `create_proposal` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.7.3 |
| List Proposals | List proposals with filters (status, category, proposer) — `get_proposals` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Get Proposal | Get a specific proposal by ID — `get_proposal` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Execute Proposal | Execute a passed proposal with logging and timelock — `execute_proposal` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.4.12 |
| Parameter Automation | Apply parameter changes to target service after execution — `parameter_automation` | [docs/governance/01-ARCHITECTURE.md](../governance/01-ARCHITECTURE.md) | ✅ | v0.10.1 |

### Voting

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Cast Vote | Cast a governance vote on a proposal — `cast_vote` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.7.3 |
| List Votes | List votes with optional filters — `get_votes` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Get Voting Power | Get voting power (includes staking 2x multiplier) — `get_voting_power` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.4.12 |
| Delegate Voting Power | Delegate voting power to another address — `delegate_voting_power` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | v0.4.12 |

### Emergency Proposals

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Emergency Proposals | Accelerated timelock, 80% quorum, 2/3 supermajority — `emergency_quorum_percent` | [docs/releases/v0.7/v0.7.4_change.log](../releases/2026/README.md#v074) | ✅ | v0.7.4 |

### On-Chain Submission

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| On-Chain Proposal Submission | Submit proposals to blockchain — `enable_onchain_submission` | [docs/governance/01-ARCHITECTURE.md](../governance/01-ARCHITECTURE.md) | ✅ | v0.7.3 |
| Vote Tally (advisory) | Votes recorded via RPC are advisory — written only on the receiving node, never propagated or applied | [docs/governance/01-ARCHITECTURE.md](../governance/01-ARCHITECTURE.md) | ⚠️ advisory (V-7) | v0.7.3 |

### Profiles & Treasury

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Profile | Create a governance profile — `create_profile` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| List Profiles | List governance profiles — `get_profiles` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Get Treasury | Get DAO treasury information — `get_treasury` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |
| Get Analytics | Get governance analytics by time period — `get_analytics` | [docs/governance/04-API_ENDPOINTS.md](../governance/04-API_ENDPOINTS.md) | ✅ | — |

### Smart Contracts

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| AITBCGovernanceToken | ERC20 token with staking and 2x voting multiplier — `AITBCGovernanceToken` | [docs/governance/03-SMART_CONTRACTS.md](../governance/03-SMART_CONTRACTS.md) | ✅ | — |
| AITBCVoting | Proposal creation, token-weighted voting, quorum — `AITBCVoting` | [docs/governance/03-SMART_CONTRACTS.md](../governance/03-SMART_CONTRACTS.md) | ✅ | — |

---
