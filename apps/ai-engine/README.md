# ai-engine

> **Skeleton stub** (generated June 2026, one line per field) — accurate as an orientation only. The service source and the page under `docs/apps/` are authoritative; expand this file when the service's behavior changes.

## Status

**under development**

## Description

Reference AI job service (`aitbc_ai`, `examples/`): paid-job intake, SQLite job store, executor loop, and HMAC-signed receipts behind the coordinator proxy on :8005. The earlier learning / modality-optimization / multimodal unit files targeted coordinator-api modules that do not exist and were removed (#3752).

## Node Type

island, hub

## GPU Required

**No**

## Service

1 systemd service(s): aitbc-ai.service

## Core Service

no

## Source

`examples/src/aitbc_ai/` job service + `tests/`

---
*Last updated: 2026-06-17*
