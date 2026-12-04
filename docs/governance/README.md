# AITBC Governance v0.4.12 Documentation

**Implementation Date:** June 7, 2026
**Status:** Complete
**Version:** v0.4.12

## Overview

AITBC v0.4.12 introduces comprehensive governance capabilities for the network, enabling decentralized decision-making through token-weighted voting, staking, and delegation mechanisms. Votes are advisory (V-7): the tally informs but does not decide execution — `GOVERNANCE_EXECUTE` is gated only by the `governance_executors` chain parameter.

## Documentation Index

- [Architecture](01-ARCHITECTURE.md) - System architecture and components
- [Database Schema](02-DATABASE_SCHEMA.md) - Tables, indexes, and migrations
- [Smart Contracts](03-SMART_CONTRACTS.md) - AITBCGovernanceToken and AITBCVoting contracts
- [API Endpoints](04-API_ENDPOINTS.md) - REST API documentation
- [CLI Commands](05-CLI_COMMANDS.md) - Command-line interface reference
- [Database Migrations](06-MIGRATIONS.md) - Alembic migration guide
- [Testing](07-TESTING.md) - Testing procedures and results
- [Configuration](08-CONFIGURATION.md) - Environment variables and settings
- [Deployment](09-DEPLOYMENT.md) - Deployment and service management
- [Security](10-SECURITY.md) - Security considerations
- [Troubleshooting](11-TROUBLESHOOTING.md) - Common issues and solutions

## Quick Start

### Service Status

```bash
sudo systemctl status aitbc-governance
curl http://localhost:8105/health
```

### CLI Commands

```bash
aitbc governance --help
aitbc governance list
aitbc governance get --proposal-id prop-123
aitbc stake --wallet-name my-wallet --amount 1000 --duration 30
# governance stake/voting-power exist only under the deprecated
# `aitbc operations governance` group — the canonical `aitbc governance`
# group has no stake or voting-power subcommand.
```

### Database Migrations

```bash
cd /opt/aitbc/apps/governance
/opt/aitbc/venv/bin/alembic upgrade head
```

### Smart Contract Tests

```bash
cd /opt/aitbc/contracts/governance
forge test
```

## References

- Service README: [apps/governance/README.md](../../apps/governance/README.md)
- Release Notes: [docs/releases/README.md](../releases/README.md) - Current release documentation
- Smart Contracts: `contracts/governance/src/`
- Tests: `contracts/governance/test/`
