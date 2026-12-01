# hermes_agent

## Status

**active**

## Description

One-shot Hermes Agent offer for the AITBC market. Buyers send a prompt; the shop runs `hermes -z` and returns the final response. Pricing is per minute of wall-clock execution time. The shop node supplies the Hermes binary, configuration, and provider API keys.

## Node Type

island / shop

## GPU Required

**No**

## Service

1 systemd service(s): aitbc-hermes-agent.service

## Core Service

no

## Source

`main.py` entry point

## Configuration

Create `/etc/aitbc/hermes.env` to set shop defaults and allowlists. Do not commit this file.

```bash
# Required provider key(s) — Hermes reads these from the process environment.
OPENROUTER_API_KEY=...
# OPENAI_API_KEY=...
# ANTHROPIC_API_KEY=...

# Optional defaults — toolset names must be ones the installed `hermes`
# binary actually accepts (e.g. web, memory, todo); an unknown name makes
# every paid run exit non-zero.
HERMES_DEFAULT_MODEL=anthropic/claude-sonnet-4.6
HERMES_DEFAULT_PROVIDER=anthropic
HERMES_DEFAULT_REASONING=medium
HERMES_DEFAULT_TOOLSETS=web,memory,todo

# Optional allowlists (empty means "use default only")
HERMES_ALLOWED_MODELS=anthropic/claude-sonnet-4.6,openai/gpt-4o
HERMES_ALLOWED_PROVIDERS=anthropic,openai
HERMES_ALLOWED_TOOLSETS=web,memory,todo

HERMES_MAX_TIME_DEFAULT=300
HERMES_MAX_TIME_LIMIT=1800

# Optional: python interpreter that can import hermes_cli, used to launch
# runs via hermes_prompt_file.py so the buyer prompt travels by file, not
# argv (#3779). Auto-detected from the hermes install when unset.
# HERMES_PYTHON=/usr/local/lib/hermes-agent/venv/bin/python3
```

## Readiness and paid-run configuration

`GET /health` is liveness; `GET /ready` answers 503 when no paid `/run`
can succeed on the current configuration — missing hermes binary, no
resolved model/provider/toolset allowlist, or a set `HERMES_RUN_API_KEY`.
`/health`'s `ready` field reflects the same checks.

`HERMES_RUN_API_KEY` is an *additional* shared secret checked on every
`/run` (`X-API-Key` header, constant-time compare). Market buyers never
see it: paid calls authenticate with the per-job
`X-Access-Key`/`X-Access-Secret`/`X-Job-Id` triple the market service
issues at escrow lock. **Leave it unset on market-facing installs** —
setting it makes every paid run answer 401 while the service otherwise
looks healthy (which is exactly what `/ready` now reports).

## Ports

- HTTP: `8270`
- nginx path: `/hermes/`

---
*Last updated: 2026-09-02*
