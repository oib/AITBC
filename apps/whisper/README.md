# whisper

> **Skeleton stub** (generated June 2026, one line per field) — accurate as an orientation only. The service source and the page under `docs/apps/` are authoritative; expand this file when the service's behavior changes.

## Status

**active**

## Description

Audio transcription service wrapping faster-whisper. Provides speech-to-text API for voice commands, meeting transcription, and audio content processing. Listens on port 8110 (`WHISPER_BIND_PORT`).

## Node Type

island

## GPU Required

**Required** — the shipped unit runs `WHISPER_DEVICE=cuda`; `WHISPER_DEVICE=cpu` exists as an override but is not a supported deployment (decode cost tracks clip length and is far too slow for paid jobs).

## Service

1 systemd service(s): aitbc-whisper.service

## Core Service

no

## Source

`main.py` entry point

---
*Last updated: 2026-06-17*
