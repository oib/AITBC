# Smart Contract Deployment Guide

**Level**: Intermediate
**Prerequisites**: Familiarity with Solidity, Hardhat, and CI/CD workflows
**Estimated Time**: 30-60 minutes
**Last Updated**: 2026-05-28
**Version**: 1.0

## Navigation Path

**🏠 [Documentation Home](../README.md)** → **🚀 Deployment** → **📜 Smart Contract Deployment**

**breadcrumb**: Home → Deployment → Smart Contract Deployment

---

## See Also

- **🔧 SETUP_PRODUCTION.md** - Production blockchain setup
- **📋 [Advanced Deployment](../deployment/README.md)** - Advanced deployment topics
- **📚 [Contracts Directory](../../contracts/)** - Contract source code

---

## Contents

- [Overview](#overview)
- [Prerequisites](#prerequisites)
- [Testnet Deployment](#testnet-deployment)
- [Mainnet Deployment](#mainnet-deployment)
- [Contract Verification](#contract-verification)
- [Monitoring and Alerts](#monitoring-and-alerts)
- [Troubleshooting](#troubleshooting)

---

## Overview

This guide covers the deployment of AITBC smart contracts to testnet and mainnet networks using automated CI/CD workflows. The deployment process includes:

- **Pre-deployment checks**: Security scans, contract tests, readiness verification
- **Contract deployment**: Automated deployment via Hardhat scripts
- **Contract verification**: Verification on block explorers (Etherscan for mainnet)
- **Monitoring setup**: Automated alerts for contract events and health
- **Smoke tests**: Post-deployment validation

---

## Prerequisites

### Required Tools

- Node.js 18+ and npm
- Hardhat framework
- Git repository access
- CI/CD runner access

### Required Secrets

> **Testnet only.** Deployer keys in CI secrets are acceptable for testnet
> deploys. **No private key for a mainnet deploy is ever stored in CI** —
> mainnet uses the disposable-deployer + multisig-owner procedure in the
> Mainnet Deployment section.

Configure the following secrets in your CI/CD system:

**For Testnet:**

- `DEPLOYER_KEY_FILE` - Path to a mode-0600 file holding the testnet deployer key (never the key itself in env/CI for anything beyond disposable testnet keys)
- `TESTNET_RPC_URL` - RPC endpoint for the `testnet` hardhat network
- `TESTNET_DEPLOYER_PRIVATE_KEY` - Fallback account source for the `testnet` network only
- `ETH_RPC_URL` / `SEPOLIA_RPC_URL` - RPC endpoint for `--network sepolia` deploys

**For Mainnet:** no deployer key in CI — see Mainnet Deployment below.

- `MAINNET_RPC_URL` - RPC endpoint for the `mainnet` network
- `ETHERSCAN_API_KEY` - API key for Etherscan verification (`hardhat verify`)

**For Monitoring:**

- `SLACK_WEBHOOK_URL` - Slack webhook for notifications
- `ALERT_EMAIL` - Email address for alerts
- `PAGERDUTY_API_KEY` - PagerDuty API key for critical alerts

### Local Setup

```bash
cd /opt/aitbc/contracts
npm install
```

---

## Testnet Deployment

### Automated Deployment via CI/CD

The testnet deployment workflow is triggered by:

- Pushing to `main` branch
- Creating a tag matching `testnet-v*`
- Manual trigger via `workflow_dispatch`

**Workflow:** `.gitea/workflows/deploy-testnet.yml` — **planned, does not exist yet**; the only Gitea workflow is `ci.yml`. Deployments are run manually (below).

### Manual Deployment

```bash
cd /opt/aitbc/contracts

# Set environment variables. The deployer key lives in a mode-0600 file —
# DEPLOYER_KEY_FILE points at it; the key itself never enters the shell
# environment, argv, or history. BRIDGE_REQUIRE_CHAIN_ID pins the chain
# the key-file path is allowed to touch.
export DEPLOYER_KEY_FILE=<path-to-testnet-key-file>
export TESTNET_RPC_URL=<testnet-rpc-url>
export BRIDGE_REQUIRE_CHAIN_ID=<expected-chain-id>

# Compile contracts
npx hardhat compile

# Run tests
npx hardhat test

# Deploy contracts — deploy-testnet.sh is a bash script, not a hardhat task
bash scripts/deploy-testnet.sh --network sepolia
```

Note: the `testnet` hardhat network is pinned to chainId 31337 and takes
its accounts from `TESTNET_DEPLOYER_PRIVATE_KEY` — it is a local stand-in,
not a real testnet. For an actual Sepolia deploy use `--network sepolia`
with the deploy scripts' `DEPLOYER_KEY_FILE` path as above.

### Contract Addresses

After deployment, record the contract addresses:

- `PaymentProcessor` - Handles payment processing
- `AgentMarketplaceV2` - Manages agent registration and job postings
- `AgentStaking` / `StakingPoolFactory` - handle staking and rewards

---

## Mainnet Deployment

### Pre-deployment Checklist

Before deploying to mainnet, ensure:

- [ ] All security scans pass
- [ ] Contract tests pass
- [ ] Code reviewed by team
- [ ] Testnet deployment successful
- [ ] Monitoring configured
- [ ] Backup of deployment keys
- [ ] Rollback plan documented

### Deployment model — mainnet (all contracts, not just the bridge)

No mainnet deployer key lives in CI secrets or on a reused account.
Every mainnet deployment — bridge or otherwise — follows this procedure:

1. **Disposable deployer.** Generate a fresh keypair, fund it with just
   enough ETH for the deploy, use it once, then discard it. The deployer
   holds no authority after the deploy.
2. **Multisig owner.** Ownership transfers at deploy time to a multisig
   (the bridge uses a 2-of-3 Safe with three separate human signers —
   decision log `docs/decisions/README.md`). Never leave ownership on an
   externally-owned deployer account.
3. **Deployment record.** Record address, tx hash, deployer, owner,
   chain, and the `contracts/` commit hash — the same fields the bridge
   deployment records carry.

```bash
cd /opt/aitbc/contracts

# The mainnet network is key-file-only: accounts come from DEPLOYER_KEY_FILE
# (mode 0600, format-checked), never from PRIVATE_KEY in the environment.
export DEPLOYER_KEY_FILE=<path-to-disposable-deployer-key-file>
export MAINNET_RPC_URL=<mainnet-rpc-url>
export BRIDGE_REQUIRE_CHAIN_ID=1

npx hardhat compile
bash contracts/scripts/security-analysis.sh
npx hardhat test
npx hardhat run scripts/deploy-mainnet.js --network mainnet
# then: transfer ownership to the multisig, discard the deployer key,
# and commit the deployment record
```

`security-analysis.sh` is a ZKReceiptVerifier-only pre-deployment gate; a
passing run is not an all-contract approval or a deployment verdict.

### Deployment Safety

Mainnet deployment includes:

- Pre-deployment security checks
- Gas optimization
- Transaction confirmation monitoring

---

## CrossChainBridge — separate deployment procedure (BR-1)

The bridge contract does **not** follow the CI-secret flow above:

- A frozen `CrossChainBridge` deployment on Sepolia is recorded in
  `contracts/deployments-bridge-sepolia.json` as deprecated — its owner key
  is unreachable. Do not send funds to it.
- The replacement deploys with a **disposable deployer key** (fresh,
  funded just for the deploy, discarded after), never a stored CI secret.
- Ownership transfers at deploy time to a **2-of-3 Safe** whose signers are
  three separate people/devices (decision log `docs/decisions/README.md`).
- Every deployment produces a full record: address, tx hash, deployer,
  owner, chain, and the commit hash of `contracts/`.

## Contract Verification

### Etherscan Verification (Mainnet)

Automated verification is performed during deployment using:

```bash
export ETHERSCAN_API_KEY=<your-etherscan-api-key>

# Verify PaymentProcessor
npx hardhat verify --network mainnet <PAYMENT_PROCESSOR_ADDRESS> --constructor-args <args-file.js>  # args files are written per-deploy; there is no tracked scripts/deployment/args/ dir

# Verify AgentMarketplaceV2
npx hardhat verify --network mainnet <AGENT_MARKETPLACE_V2_ADDRESS> --constructor-args <args-file.js>

# Verify the staking contract
npx hardhat verify --network mainnet <STAKING_CONTRACT_ADDRESS> --constructor-args <args-file.js>
```

### Testnet Verification

Testnet verification uses the same `hardhat verify` task against the
testnet's block explorer — Sepolia verifies through Etherscan with the
same `ETHERSCAN_API_KEY`:

```bash
export ETHERSCAN_API_KEY=<your-etherscan-api-key>

npx hardhat verify --network sepolia <CONTRACT_ADDRESS> <constructor-args...>
```

---

## Monitoring and Alerts

### Contract Monitoring Setup

Automated monitoring is configured during deployment:

```bash
bash /opt/aitbc-ops/scripts/monitoring/setup-contract-monitoring.sh <network>
```

This creates:

- Prometheus metrics configuration
- Contract event monitoring
- Health check endpoints

### Alert Configuration

Automated alerts are configured for:

**Critical Alerts:**

- Contract downtime
- Critical balance low
- High failure rate

**Warning Alerts:**

- Unusual withdrawal activity
- Gas price spikes
- Reward distribution delays

**Info Alerts:**

- Low market activity
- Successful deployments

### Alert Channels

Alerts are sent to:

- Slack (configured channels)
- Email (ALERT_EMAIL)
- PagerDuty (critical alerts only)

### Monitoring Verification

Verify monitoring is working:

```bash
bash /opt/aitbc-ops/scripts/monitoring/verify-monitoring.sh <network>
```

---

## Troubleshooting

### Deployment Fails

**Check:**

- RPC endpoint is accessible
- Private key is correct and has sufficient funds
- Network is not congested (gas prices)
- Contract compilation successful

**Solution:**

```bash
# Check RPC connectivity
curl -X POST $RPC_URL -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","method":"eth_blockNumber","params":[],"id":1}'

# Check account balance
npx hardhat run scripts/check-balance.js --network <network>
```

### Verification Fails

**Check:**

- Contract address is correct
- Constructor arguments match deployment
- API key is valid
- Contract is already verified

**Solution:**

```bash
# Check if already verified
curl https://api.etherscan.io/api?module=contract&action=getabiaddress&address=<CONTRACT_ADDRESS>&apikey=<API_KEY>

# Re-verify with correct arguments
npx hardhat verify --network <network> <ADDRESS> <CONSTRUCTOR_ARGS>
```

### Monitoring Not Working

**Check:**

- Monitoring service is running
- Prometheus is accessible
- Alertmanager is running
- Configuration files are valid

**Solution:**

```bash
# Check service status
systemctl status aitbc-monitoring.service

# Check Prometheus
curl http://localhost:9090/-/healthy

# Check Alertmanager
curl http://localhost:9093/-/healthy
```

---

## 📝 **Deployment Checklist**

### Testnet

- [ ] Environment variables configured
- [ ] Contracts compile successfully
- [ ] Tests pass
- [ ] Manual deployment tested
- [ ] Monitoring configured
- [ ] Verification successful
- [ ] Smoke tests pass

### Mainnet

- [ ] All testnet checks pass
- [ ] Security scan clean
- [ ] Code review complete
- [ ] Team approval received
- [ ] Backup keys secured
- [ ] Rollback plan ready
- [ ] Monitoring configured
- [ ] Notification channels tested
- [ ] Deployment executed
- [ ] Verification complete
- [ ] Smoke tests pass
- [ ] Monitoring verified

---

## 🔄 **Related Workflows**

None of the workflows below exist — `.gitea/workflows/` and
`.github/workflows/` contain only `ci.yml`. Deploy, test, and scan steps are
run manually via `contracts/scripts/` (`deploy-testnet.sh`,
`deploy-mainnet.js`, `security-analysis.sh`, forge/hardhat tests in CI).

---

*Last updated: 2026-04-29*
*Version: 1.0*
*Status: Active*
