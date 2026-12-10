# Redis fleet layout

**Last updated:** 2026-12-10

Operational map of how AITBC services use the **single fleet Redis instance** (typically `redis.service` on loopback). This complements [Environment configuration](environment-configuration.md) (`REDIS_URL` and secrets) and the Redis plugin audit (#4545).

> **Convention, not enforcement:** logical database indexes and key prefixes are defined in application defaults and env files. A mis-set `REDIS_URL` can cause collisions across services on the same DB.

## Logical database indexes

| Service / component | Config source | Default DB | Notes |
|---|---|---|---|
| Blockchain node (cache, leases, hub keys) | `REDIS_URL` | **0** | Gossip may use `GOSSIP_BROADCAST_URL` / same URL |
| Trading (gossip subscriber, lease tracker) | `REDIS_URL` | **0** | Pub/sub channels for offers |
| Coordinator API (`RedisStateManager`, Ollama queue) | `REDIS_URL` | **0** | Keys under `aitbc:coordinator:*`, `aitbc:ollama:*` |
| GPU edge (queue mirror) | `REDIS_URL` | **0** | `aitbc:gpu:queue:{gpu_id}` |
| Auth (`aitbc.auth.middleware.RateLimiter`) | `REDIS_URL` | **0** | `ratelimit:{user_id}:{role}` |
| Agent coordinator (registry, messages, workflows, nonces) | `REDIS_URL` | **1** | Default in `agent_app` lifespan / config |
| Pool hub (miners, rankings, match queue) | `POOLHUB_REDIS_URL` / settings | **4** | Namespace `poolhub:*` |

Governance and exchange systemd units may reference `REDIS_URL` in comments; **no Python Redis client usage** was found in those apps as of the #4545 audit.

## Key and channel prefixes

| Prefix / pattern | Type | Owner | Criticality |
|---|---|---|---|
| `poolhub:miner:*`, `poolhub:rankings:*`, `poolhub:match-requests` | hash / zset / list | pool-hub | **High** — live matching |
| `poolhub:events:*` | pub/sub channel | pool-hub | Medium |
| `aitbc:coordinator:{namespace}:*` | string / hash | coordinator-api | **High** — router/oracle state |
| `aitbc:ollama:queue`, `aitbc:ollama:result:*` | list / string | coordinator-api | **High** — inference queue |
| `aitbc:gpu:queue:*` | sorted set | gpu edge | Medium — mirror of edge queue |
| `agent:*`, `subscription:*`, message keys | string | agent-coordinator | **High** — registry + messaging |
| `lease:subscriber:*`, `lease:subscribers` | hash / set | blockchain-node | **High** — subscription leases |
| `hub:{node_id}` | string (TTL) | blockchain-node | Medium |
| `account_balance:*`, `chain_state:*` (via `RedisCache` prefixes) | string | blockchain-node cache | Medium — cache; invalidation uses SCAN |
| `ratelimit:*` | sorted set | shared auth middleware | Medium — abuse prevention |
| `pbft.*.{chain_id}`, `offers.{chain_id}`, `agent_events` | pub/sub **channels** | gossip backends | **Critical** — consensus / market fan-out |

Gossip topic names are **channel names**, not key prefixes; they share the same Redis server and DB as configured in `GOSSIP_BROADCAST_URL` / `REDIS_URL`.

## Connection and security practice

- **URL:** fleet ships credentialed `REDIS_URL` in `/etc/aitbc/blockchain-secrets.env` and/or `redis.env` (see node env layout). Prefer full URL including password; loopback bind is the default deployment assumption.
- **TLS:** application code uses `redis://` / `rediss://` via URL; use `rediss://` only if Redis is exposed beyond loopback.
- **ACLs:** Redis 6+ ACL users per service (`~poolhub:*`, `~aitbc:coordinator:*`, `+@read +@write -@dangerous`) are recommended for live fleet hardening; not enforced in application code.
- **Observability:** monitor `used_memory`, `connected_clients`, `rejected_connections`, and **SLOWLOG** (residual `KEYS` showed up in audit before #4545 SCAN fix).

## Related code

- Shared cache: `aitbc/caching/redis_cache.py` (`delete_matching` / SCAN invalidation)
- Auth rate limit: `aitbc/auth/middleware.py` (`RateLimiter`, async Redis)
- Pool hub keys: `apps/pool-hub/src/poolhub/storage/redis_keys.py`
