# edge

> **Skeleton stub** (generated June 2026, one line per field) — accurate as an orientation only. The service source and the page under `docs/apps/` are authoritative; expand this file when the service's behavior changes.

## Status

**active**

## Description

Edge computing service for offloading compute tasks from the hub to local nodes. Handles task distribution, result collection, and edge-local caching.

## Node Type

island

## GPU Required

**Optional**

## Service

1 systemd service(s): aitbc-edge.service

## Core Service

no

## Source

`src/` directory with 25 Python file(s)

---
*Last updated: 2026-06-17*

## Database migrations

```bash
cd apps/edge && PYTHONPATH=src ../../venv/bin/python -m alembic upgrade head
```

The target database is resolved through `aitbc_edge.config.settings` — the same source the
running service uses, so the two cannot disagree — and **printed to stderr before anything
runs**. Check that line before letting a migration proceed.

To override the Edge migration target, set both `DATABASE_ADAPTER` and
`DATABASE_URL`. The URL scheme must match the adapter; bare `URL` and
`ADAPTER` are ignored. A lone `DATABASE_URL` does not redirect Edge.
To run against an existing scratch copy:

```bash
DATABASE_ADAPTER=sqlite DATABASE_URL=sqlite:////path/to/copy.db \
  PYTHONPATH=src ../../venv/bin/python -m alembic upgrade head
```

## Paid compute admission

Paid compute admission is read-only validation before a request is enqueued; it never initiates a transaction or moves funds.

- `EDGE_ESCROW_PROVIDER_WALLET` is the canonical provider wallet expected on the locked chain escrow.
- `EDGE_MIN_ESCROW_AIT` is the positive per-request escrow floor in AIT.
- Neither setting has a default. Paid compute returns HTTP 503 if either is missing or the provider wallet is malformed. An invalid floor is rejected when settings load.
- The caller needs a signed JWT `wallet` claim matching the escrow buyer. That claim must come from wallet-authenticated agent login or another trusted issuer; Edge only consumes the verified claim.
- `expected_amount` remains an optional caller-declared ceiling checked in addition to the operator floor. It cannot reduce or bypass `EDGE_MIN_ESCROW_AIT`.
- `/health` reports the admission state as `payment_policy`: `configured`, `unconfigured` (verification on but a key is missing — paid requests 503), or `disabled` (`REQUIRE_PAYMENT_VERIFICATION=false`). The provider wallet value is never exposed. `apps/edge/edge.env.example` documents the full env file.

## Registered GPU inventory

Set `EDGE_GPU_MINER_ID` to the local miner's public `MINER_ID`. When it is
unconfigured, edge GPU inventory routes report 503 rather than guessing which
registered GPUs belong to this node. `GPU_SERVICE_API_KEY` is required when the
GPU service has authentication enabled. The consumer GPU catalogue is never used
as node inventory. Old unscoped mirror rows are no longer served as inventory,
and no automatic purge is performed.
