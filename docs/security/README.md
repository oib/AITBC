# Security documentation

Start with the [security overview](SECURITY.md) — it summarizes the actual
posture and links the policies. The former generic checklists (RBAC,
password rules, input encoding, …) were boilerplate and were removed;
what remains is AITBC-specific.

## Operational hardening guides

- [API key management](api-key-management.md) — key generation, storage, rotation
- [Firewall rules](firewall-rules.md) — UFW/iptables configuration
- [Database security](database-security.md) — PostgreSQL hardening and backup encryption
- [SSL/TLS configuration](ssl-tls-configuration.md) — certificate management
- [Incident response](incident-response.md) — incident procedures
- [Vulnerability scanning](vulnerability-scanning.md) — dependency and code scanning
- [Dependency monitoring](DEPENDENCY_MONITORING.md)

## Architecture and models

- [Security architecture](2_security-architecture.md)
- [Threat model](threat-model.md) and
  [bridge threat model](../architecture/bridge-threat-model.md)
- [Bridge custodian](bridge-custodian.md) — payout wallet, envelope model
- [Key escrow threshold](KEY-ESCROW-THRESHOLD.md)

## Audits and findings

- [Audit framework](4_security-audit-framework.md) — how audits are run today
- [Threat model](threat-model.md) and [bridge threat model](../architecture/bridge-threat-model.md)
- [Incident response](incident-response.md) and [vulnerability scanning](vulnerability-scanning.md)
- Historical v0.2.0 audit summaries and remediation plans were archived; use
  [audit framework](4_security-audit-framework.md), [threat model](threat-model.md),
  and [bridge threat model](../architecture/bridge-threat-model.md) instead.

## Wallets and economics

- [Agent wallet protection](SECURITY_AGENT_WALLET_PROTECTION.md)
- [Performance features](performance-features.md)

See also [policies/](policies/) for project policies.
