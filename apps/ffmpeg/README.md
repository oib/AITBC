# ffmpeg

> **Skeleton stub** (generated June 2026, one line per field) — accurate as an orientation only. The service source and the page under `docs/apps/` are authoritative; expand this file when the service's behavior changes.

## Status

**active**

## Description

Media processing service wrapping FFmpeg for video/audio transcoding, conversion, and format normalization. The shipped service requires FFmpeg support for its configured accelerator.

## Node Type

island

## GPU Required

**Required for the default CUDA configuration.** The service refuses jobs if FFmpeg does not list the configured `FFMPEG_HW_ACCEL` backend.

Resolution accepts `1080p` (the default), `720p`, `480p`, or `original`. Named resolutions fit the video inside that width-and-height box while preserving aspect ratio and rounding to encoder-compatible even dimensions; `original` disables scaling. CUDA encoding supports `h264` and `hevc` only. WebM requires `vp9`, so WebM output is not available under the default CUDA configuration.

## Service

1 systemd service(s): aitbc-ffmpeg.service

## Core Service

no

## Source

`main.py` entry point

---
*Last updated: 2026-06-17*
