# Security

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 10. Security

### Secret Management

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Secret Expiration | Automatic TTL-based expiration for secrets (library — not consumed by services for `/etc/aitbc` secrets) — `default_ttl_hours` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Secret Rotation | Version tracking for secret updates (library — not consumed by services) — `rotate_secret` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Encryption Key Rotation | Master key rotation with re-encryption (library — not consumed by services) — `rotate_encryption_key` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |

### Input Validation

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Private Key Validation | Format and length checking for Ethereum private keys — `validate_ethereum_private_key` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Chain ID Validation | Positive integer validation for chain IDs — `validate_chain_id` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Contract Address Validation | Ethereum address format checking — `validate_contract_address` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Gas Parameter Validation | Reasonable bounds checking for gas price and limit — `validate_gas_price` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |

### Caching & Performance

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Blockchain Caching | Different TTL for accounts, blocks, transactions — `blockchain_cache` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Cache Invalidation | Event-driven cache consistency — `cache_invalidation` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |
| Redis Integration | Distributed caching support — `RedisCache` | [docs/security/performance-features.md](../security/performance-features.md) | ✅ | — |

### Authentication & Authorization

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| JWT Authentication | JWT-based authentication — `create_access_token` | [security overview](../security/SECURITY.md) | ✅ | — |
| RBAC | Role-based access control — `require_role` | [security overview](../security/SECURITY.md) | ✅ | — |
| API Key Management | API key management for service-to-service — `APIKeyManager` | [docs/security/api-key-management.md](../security/api-key-management.md) | ✅ | — |

### Rate Limiting

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Rate Limiting Middleware | Rate limiting for API endpoints — `RateLimitMiddleware` | [security overview](../security/SECURITY.md) | ✅ | — |
| Custom Key Functions | Custom rate limit key functions — `client_ip_for_rate_limit` | [security overview](../security/SECURITY.md) | ✅ | — |

### Audit & Monitoring

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Audit Logging | Comprehensive audit logging for security events — `audit_log` | [security overview](../security/SECURITY.md) | ✅ | — |
| Security Architecture | Overall security architecture — `security_headers` | [docs/security/2_security-architecture.md](../security/2_security-architecture.md) | ✅ | — |
| Threat Model | Threat modeling documentation — documentation only — no code artifact to verify | [docs/security/threat-model.md](../security/threat-model.md) | ⚠️ | — |
| Security Audits | Security audit framework and findings — `security_audit` | [security overview](../security/SECURITY.md), [bridge threat model](../architecture/bridge-threat-model.md), [audit framework](../security/4_security-audit-framework.md) | ✅ | — |
| Route Security Matrix | Route-level security requirements — `security_matrix` | [docs/architecture/route_security_matrix.md](../architecture/route_security_matrix.md) | ✅ | — |

---
