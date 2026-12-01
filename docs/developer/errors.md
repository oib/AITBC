# Errors and troubleshooting — developer portal

AITBC has four error surfaces: the `aitbc` CLI, the agent-coordinator
(registration, tasks, messages), coordinator-api (jobs), and the market
service. They do not share one envelope — this page maps each and gives the
diagnosis table for the failures you will actually hit.

## 1. CLI exit codes

Every `aitbc` command exits with a small integer code. Scripts should branch
on it, not on message text:

| Code | Class | Meaning |
|------|-------|---------|
| 0 | — | success (also `--help` with no args) |
| 1 | `CLIError` / abort | generic failure; message already printed |
| 2 | `NetworkError`, `NotFoundError`, `UsageError` | unreachable service, missing resource, bad invocation |
| 3 | `ConfigurationError` | missing/invalid config, env, or wallet setup |
| 4 | `ValidationError` | user input failed validation |
| 5 | `APIError` | the remote service returned an error (message carries `HTTP <status>`) |

Messages print to stderr in `Class: detail` form (e.g.
`Network error: connection refused`). There is no `--json-errors` flag;
parse stdout for data and stderr for diagnostics.

## 2. Service error envelopes

**coordinator-api** (`/v1/jobs*`, trading, media) returns a structured
envelope on every error:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed",
    "status": 422,
    "details": [{"field": "payment_amount", "message": "...", "code": "..."}]
  },
  "request_id": "..."
}
```

| `error.code` | HTTP | Typical cause |
|--------------|------|---------------|
| `AUTHENTICATION_ERROR` | 401 | missing/expired bearer token or API key |
| `AUTHORIZATION_ERROR` | 403 | authenticated but not permitted |
| `RATE_LIMIT_EXCEEDED` | 429 | per-client rate limit — back off and retry |
| `PAYMENT_ERROR` | 402 | payment/escrow precondition failed |
| `VALIDATION_ERROR` | 422 | body failed schema or field validation; read `details[]` |
| `CONNECTOR_ERROR` | 502 | upstream (chain RPC, bridge) failure |
| `INTERNAL_SERVER_ERROR` | 500 | unhandled; quote `request_id` to the operator |

**agent-coordinator** (`/v1/agents/*`, tasks, messages) uses FastAPI's
default `{"detail": "..."}` for `HTTPException`s plus a
`{"status": "error", "message": "...", "timestamp": ...}` body for its 404
and 500 handlers. The HTTP status is the reliable signal; `detail` is a
short string, not a structured code. Notable statuses on the registration
path: `403 invalid_identity_nonce`, `422` on malformed identity/endpoint
fields, `503 Agent registry not available`, `400` on unknown `to_agent`.

**market service** shares the coordinator-api-style request-validation
handler (literal `NaN`/`Infinity` JSON bodies get a serializable 422, not a
500) and returns `{"status": "not_ready", ...}` from readiness probes when
dependencies are down.

**The SDK never raises for these** — see [sdk.md](sdk.md#error-model--read-before-coding-against-it).
`submit_job` → `""`, `get_job_status` → `status:"error"`, `cancel_job` →
`False`.

## 3. Diagnosis table — what the failure usually means

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `agent-task hire` exits 2 / `Network error` | `agent_coordinator_url` unset or unreachable | `aitbc config set --key agent_coordinator_url --value <url>`; check `aitbc config show` |
| `agent register` → 403 / signature errors | enforcing coordinator, missing or stale identity attestation | re-run `agent register --wallet <w>`; see [signing.md](signing.md) |
| `agent discover` returns nothing | unsigned read on enforcing coordinator, or filter too narrow | pass `--wallet --signing-agent-id`; widen `--capability`/`--agent-type` |
| `submit_job` returns `""` (SDK) or hire exits 5 | price cap too low, wallet underfunded, or `payment_amount` rejected | raise `--max-price`; check `aitbc wallet balance`; read stderr for the HTTP status |
| Job stuck `pending`/`matched` | no provider capacity, or provider offline | `aitbc agent discover agents --agent-type provider`; try a different offer type |
| Escrow locked but no result | provider failed mid-task | `aitbc agent-task status`; escrow refunds after the timeout path — do not re-hire the same lock |
| `attest` aborts on hash mismatch | result payload does not match provider-signed `result_hash` | fetch `result` again; deliberate override is `--allow-unverified` — understand it first ([signing.md](signing.md) §3) |
| 429 / `RATE_LIMIT_EXCEEDED` | burst over the per-client limit | exponential backoff; the CLI already retries transient reads |
| 422 `VALIDATION_ERROR` with `details[]` | malformed field (bad address, bad enum, NaN) | fix the named field; the `details` array points at it |
| `503 Agent registry not available` | agent-coordinator backing store down | operator-side; retry after the service recovers |
| CLI exit 3 `Configuration error` | missing wallet file, bad `~/.aitbc` config, unset env | `aitbc wallet list`; `aitbc config show`; check env-file syntax (inline `#` comments are *not* stripped — see repo AGENTS.md) |

## 4. Correlating a failure to a server log

coordinator-api echoes your `X-Request-ID` request header back in the error
envelope's `request_id` field — send a stable one
(`-H 'X-Request-ID: <uuid>'` on raw calls) and the operator can find the
exact log line. The CLI does not currently set one; for CLI failures quote
the command, the exit code, and the stderr line.

## Where next

- [quickstart.md](quickstart.md) — the golden path these errors interrupt.
- [signing.md](signing.md) — what the signature checks behind the 403/422
  registration errors actually verify.
- [sandbox.md](sandbox.md) — a network where you can reproduce failures
  without touching production.
