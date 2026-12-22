# Infrastructure

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 12. Infrastructure

### Deployment

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Systemd Services | Systemd service configuration for all services — `aitbc-blockchain-node.service` | [docs/infrastructure/SYSTEMD_SERVICES.md](../infrastructure/SYSTEMD_SERVICES.md) | ✅ | — |
| Production Architecture | Production deployment architecture — `MARKET_ROLE` | [docs/infrastructure/PRODUCTION_ARCHITECTURE.md](../infrastructure/PRODUCTION_ARCHITECTURE.md) | ✅ | — |
| Genesis Generation | Genesis block generation procedures — `genesis_builder` | [docs/infrastructure/genesis_generation.md](../infrastructure/genesis_generation.md) | ✅ | — |
| Virtual Environment | Python virtual environment configuration — `PYTHONPATH` | [docs/infrastructure/VIRTUAL_ENVIRONMENT.md](../infrastructure/VIRTUAL_ENVIRONMENT.md) | ✅ | — |

### Operations

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Runtime Directories | Directory structure for runtime data — `AITBC_DATA_DIR` | [docs/infrastructure/RUNTIME_DIRECTORIES.md](../infrastructure/RUNTIME_DIRECTORIES.md) | ✅ | — |
| Logs Organization | Log file organization and management — `LOG_DIR` | [docs/infrastructure/RUNTIME_DIRECTORIES.md](../infrastructure/RUNTIME_DIRECTORIES.md) | ✅ | — |
| Network Security | Network security recommendations — `ufw` | [docs/infrastructure/NETWORK_SECURITY_RECOMMENDATIONS.md](../infrastructure/NETWORK_SECURITY_RECOMMENDATIONS.md) | ✅ | — |
| Microservices Migration | Status of microservices migration — `api_gateway` | [Monitoring setup](../infrastructure/monitoring-setup.md), [active apps](../architecture/active_apps.md) | ✅ | — |

### Monitoring

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Health Checks | Health check endpoints for all services — `/health` | [docs/deployment/health-checks.md](../deployment/health-checks.md) | ✅ | — |
| Readiness Checks | Readiness checks for database connectivity — `readiness` | [docs/features/readiness-checks.md](./readiness-checks.md) | ✅ | — |
| Prometheus Metrics | Prometheus metrics endpoints — `get_prometheus_metrics` | [docs/features/prometheus-metrics.md](./prometheus-metrics.md) | ✅ | — |
| Request Logging | Structured request logging with request ID correlation — `RequestLoggingMiddleware` | [docs/features/request-logging.md](./request-logging.md) | ✅ | — |
| Performance Logging | Request performance timing middleware — `PerformanceLoggingMiddleware` | [docs/features/performance-logging.md](./performance-logging.md) | ✅ | — |

---
