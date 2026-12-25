# Deployment Documentation

This directory contains production deployment guides and procedures for the AITBC platform.

**Note:** For initial setup and onboarding, see [Getting Started](../getting-started/).

## Production Deployment Guides

- [Single Server](single-server.md) - Single server production deployment
- [Multi Server](multi-server.md) - Multi-server deployment
- > **Historical:** Staging runbook drafts were archived; use [single-server](single-server.md)
  and [configuration](configuration.md) for live deployment paths.
- [Configuration](configuration.md) - Environment configuration
- [Redis fleet layout](redis-fleet.md) - logical DB indexes, key prefixes, and gossip channels
- [Script environment variables](script-environment.md) - the `AITBC_*` variables the operational scripts read
- [SSL/TLS Configuration](../security/ssl-tls-configuration.md) - SSL/TLS configuration
- [Health Checks](health-checks.md) - Service health monitoring
- [Deploy manifests](deploy-manifest.md) - signed code-deploy attestation (`aitbc-deploy-manifest/v1`)
- [Fleet rollout checklist](fleet-rollout-checklist.md) - pin one `main` commit across all hosts during ff waves (#5303)
- [Service Troubleshooting](../troubleshooting/service-management.md) - Common service issues

## Additional Deployment Documentation

- [Deployment Dependencies](DEPENDENCIES.md) - System-level dependencies for deployment
- [Service Users](SERVICE_USERS.md) - Service user management and unification
- [SMART_CONTRACT_DEPLOYMENT.md](SMART_CONTRACT_DEPLOYMENT.md) - Smart contract deployment procedures
- bc-2 Environment Set (`aitbc-ops:docs/deployment/bc2-environment-set.md`) - the `bc-2` chain environment-variable set (reset planning)
- bc-2 Consumers (`aitbc-ops:docs/deployment/bc2-consumers.md`) - the `bc-2` cut-day consumer table (reset planning)
- [bc-2 Reset Runbook](bc2-reset-runbook.md) - the `bc-2` reset-day plan (planning only; nothing authorized)
- bc-2 Drain Checklist (`aitbc-ops:docs/deployment/bc2-drain-checklist.md`) - old-chain items to settle or clear before the cut (reset planning)
- [bc-2 Host Inventory](bc2-host-inventory.md) - per-host unit/timer/store-file census the runbook's C1/C2 steps act on (reset planning)
- bc-2 Alert Window (`aitbc-ops:docs/deployment/bc2-alert-window.md`) - what monitoring does through the cut: procedural silence, expected noise, post-cut green checks (reset planning)
- [bc-2 Post-Cut Owed Items](bc2-post-cut-owed.md) - everything the cut leaves undone, ordered and gated (reset planning)
- bc-2 Post-PONR Failure Modes (`aitbc-ops:docs/deployment/bc2-post-ponr-failures.md`) - what can fail after the first seal, the options per mode, and the two-minute decision tree (reset planning)
- [bc-2 Genesis Inputs](bc2-genesis/) - the pinned allocation + class manifest the bc-2 genesis build consumes, sha256-pinned by a drift test (reset planning)
- bc-2 Sepolia Redeploy Checklist (`aitbc-ops:docs/deployment/bc2-sepolia-redeploy-checklist.md`) - the operator-owned Sepolia bridge redeploy for bc-2: pre-sign checks, Safe exec table, post-deploy reads (reset planning)
- Sepolia REDEPLOY-3 Checklist (`aitbc-ops:docs/deployment/sepolia-redeploy-3-checklist.md`) - the operator-owned CrossChainBridge redeploy carrying the #795 quorum redesign and EIP-712 signatures (#3787)

## See Also

- [Getting Started](../getting-started/) - Initial setup and onboarding
- [Prerequisites](../getting-started/installation/prerequisites.md) - System and software requirements
- [Service Ports Reference](../reference/SERVICE_PORTS.md) - Complete port configuration reference
- [Security Best Practices](../security/) - Security guidelines for deployment

- [Network Policy](NETWORK_POLICY.md) - Service exposure and binding policy
