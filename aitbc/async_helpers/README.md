# aitbc.async_helpers

Small async/sync bridge utilities used by FastAPI services, CLI helpers, and other
code that imports the monorepo root `aitbc` package. They wrap common `asyncio`
patterns (bounded concurrency, timeouts, batching, sync↔async adapters) so callers
do not reimplement them in every service.

See the [documentation index](../../docs/README.md) for how root `aitbc/` modules map
to the fleet; this directory is the source of truth for the helpers listed below.

## Status

**root package module** — not a deployable unit; installed with the editable `aitbc`
package (see [packages/](../../packages/README.md) for how shared Python packages
relate to this tree).

## Description

`aitbc.async_helpers` is a thin module over `asyncio`: run coroutines from sync
contexts, cap parallel `gather`, time out long awaits, pace batch work, and poll
until a condition holds. It sits below app services and above the event loop — no
network or chain dependencies.

Typical consumers are services that mix blocking libraries with async HTTP/RPC
handlers and want consistent concurrency limits across endpoints.

## Stack placement

```
apps/* (FastAPI) / cli/*  →  aitbc.async_helpers  →  asyncio
```

Related shared I/O patterns live in [`aitbc.network`](../network/README.md)
(`AITBCHTTPClient`, async client variants).

## Development

Imports resolve through the repo-root `aitbc` install. On fleet dev nodes use
`/opt/aitbc/venv/bin/python` with `PYTHONPATH` including `/opt/aitbc` (worktrees
mirror the same layout; pre-commit mypy uses the IDE reference venv per
`AGENTS.md`).

## Public API

Re-exported from `aitbc.async_helpers` (`__init__.py`):

| Symbol | Role |
|--------|------|
| `run_sync` | Await a coroutine from async code (task wrapper) |
| `gather_with_concurrency` | `asyncio.gather` with a semaphore limit |
| `run_with_timeout` | `wait_for` with optional default on timeout |
| `batch_process` | Process a list in batches with inter-batch delay |
| `sync_to_async` / `async_to_sync` | Decorators bridging sync and async callables |
| `wait_for_condition` | Poll an async predicate until true or timeout |

Implementation: `async_helpers.py`.

## Usage

```python
from aitbc.async_helpers import gather_with_concurrency, wait_for_condition

results = await gather_with_concurrency([fetch(i) for i in ids], limit=5)
ok = await wait_for_condition(chain_ready, timeout=60.0)
```

## Related documentation

- [Component READMEs (aitbc/)](../../docs/README.md#component-readmes)
- [Development setup](../../docs/development/2_setup.md)

---
*Last updated: 2026-12-22*
