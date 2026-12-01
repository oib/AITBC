# gpu

> **Skeleton stub** (generated June 2026, one line per field) — accurate as an orientation only. The service source and the page under `docs/apps/` are authoritative; expand this file when the service's behavior changes.

## Status

**active**

## Description

GPU market and resource management service. Tracks GPU availability, allocates GPU resources to jobs, and manages GPU profiles for different workload types.

## Node Type

hub, island

## GPU Required

**Yes**

## Service

1 systemd service(s): aitbc-gpu.service

## Core Service

no

## Source

`src/` directory with 9 Python file(s)

---
*Last updated: 2026-06-17*

## Database migrations

```bash
cd apps/gpu && PYTHONPATH=src ../../venv/bin/python -m alembic upgrade head
```

The target database is resolved from `DATABASE_URL`, defaulting to
`sqlite:////var/lib/aitbc/data/gpu_service.db`, and **printed to stderr before anything
runs** — check that line before letting a migration proceed. To run against an existing scratch copy:

```bash
DATABASE_URL=sqlite:////path/to/copy.db PYTHONPATH=src ../../venv/bin/python -m alembic upgrade head
```

GPU reads `DATABASE_URL` directly; it does not use `DATABASE_ADAPTER` to
select this target. Edge instead requires a matching `DATABASE_ADAPTER` and
`DATABASE_URL` pair. Do not reuse the GPU override command for Edge.
