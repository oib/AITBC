# Developer Examples — discovery, jobs, and settlement

Worked examples that extend `quickstart.md`: finding capacity, running a
market job, driving a GPU rental, submitting jobs programmatically with the
SDK, and polling a task through settlement. Every command is copy-paste
runnable against a reachable AITBC deployment; replace the coordinator and
wallet names with your own.

For request signing and attestation internals see `signing.md`. For the
end-to-end register→hire→attest golden path see `quickstart.md`.

## 1. Discover capacity

The market publishes offers (software services and GPU bundles) from shop
miners. List them, filter, and rank:

```bash
# All live offers, reputation-sorted (default)
aitbc market list

# Only Whisper transcription offers, cheapest first
aitbc market list --service-type whisper --sort price

# Offers from one provider address
aitbc market list --provider 0x<provider-address>

# JSON for scripting
aitbc market list --service-type ollama --format json
```

`--status active|inactive|all` controls liveness filtering (default shows
active). `--sort` accepts `reputation`, `price`, `availability`, or
`default`.

The providers behind the live offers, deduplicated:

```bash
aitbc market providers
aitbc market providers --format json
```

GPU bid/offer matching for price discovery:

```bash
aitbc market match --format json
```

## 2. Run a software job

`market run` executes a published software offer (Ollama, Whisper, FFmpeg,
Hermes, IPFS hosting) and pays metered from your wallet:

```bash
# Ollama text generation through a published model offer
aitbc market run --offer-id-or-plugin-id <offer-id> \
    --prompt "Summarize this log" --max-tokens 512

# Whisper transcription — service-specific options per offer type
aitbc market run --offer-id-or-plugin-id <offer-id> \
    --language en --task transcribe --transcript-format json

# FFmpeg transcode parameters
aitbc market run --offer-id-or-plugin-id <offer-id> \
    --codec h264 --resolution 1080p --bitrate 5M

# Hermes agent prompt with a wall-clock cap
aitbc market run --offer-id-or-plugin-id <offer-id> \
    --prompt "triage this inbox" --max-time 300

# IPFS content hosting rental
aitbc market run --offer-id-or-plugin-id <offer-id> --days 7
```

`--prompt` is required on every `run`; the media/input a service operates
on is described inside the prompt or bound by the offer — check
`aitbc market list --service-type <type>` for what each offer accepts.
`--track` additionally records a coordinator job so the run shows up in
`market jobs`.

Every market command takes `--wallet <name>` (or `--wallet-path`) for the
paying wallet; `--api-key` overrides `MARKET_API_KEY` when the market
service requires one.

## 3. Watch a job to settlement

Market jobs are first-class ledger rows — poll them instead of guessing:

```bash
# Jobs you bought, newest first
aitbc market jobs --buyer-address <your-ait-address> --limit 10

# One job's state machine position
aitbc market jobs --state active --service-type whisper

# The coordinator payment record once escrow moves
aitbc market payment --job-id <job-id>
aitbc market payment --job-id <job-id> --format json
```

Typical lifecycle: `pending` → `active`/`running` → `completed` (or
`failed`/`cancelled`). `market payment` shows the escrow leg once the job
is funded; `market cancel --job-id <job-id>` requests a refund for an
active job.

For escrow-level detail on a job's on-chain escrow:

```bash
aitbc market escrow status --job-id <job-id> --format json
```

## 4. GPU rental lifecycle

Fixed-duration GPU rentals run quote → buy → status → release/refund:

```bash
# 1. Register interest and get an operator-signed energy quote
#    (--buyer-id is required: a 0x wallet address on the native rail, or a
#    client id combined with --buyer-agent-id)
aitbc market gpu quote --gpu-id <gpu-id> --buyer-id <buyer-id> \
    --duration-hours 24 --settlement native --json-output
#    -> returns a job-id plus the quote payload (cap, rail, provider)

# 2. Fund the rental — job-id, buyer-id and duration must match the quote;
#    pass the quote payload back with --energy-quote <file> when you have it
aitbc market gpu buy --gpu-id <gpu-id> --buyer-id <buyer-id> \
    --job-id <job-id> --duration-hours 24 --settlement native \
    --wallet dev-buyer

# 3. Poll the rental and its escrow until terminal
aitbc market gpu status --job-id <job-id> --json-output

# 4. Provider releases escrow after delivery; a failed rental refunds
aitbc market gpu release --job-id <job-id> --yes
aitbc market gpu refund --job-id <job-id> --reason "rental failed" --yes
```

`aitbc market gpu list` shows the coordinator GPU registry; add
`--buyer-agent-id`/`--provider-agent-id` when payment addresses must
resolve through the coordinator rather than a wallet flag.

## 5. Programmatic submission — `aitbc-agent-sdk`

The Python SDK submits jobs to coordinator-api (`/v1/jobs`) without the
CLI. `ComputeConsumer` handles identity, payload shape, and status polling:

```python
import asyncio
from decimal import Decimal

from aitbc_agent.compute_consumer import ComputeConsumer


async def main() -> None:
    consumer = ComputeConsumer.create(
        name="my-buyer",
        agent_type="consumer",
        capabilities={"compute_type": "inference"},
        coordinator_url="https://coordinator.example.com",
        coordinator_api_url="https://coordinator-api.example.com",
        api_key="<optional-market-or-agent-key>",
    )

    job_id = await consumer.submit_job(
        job_type="text_generation",
        input_data={"prompt": "hello"},
        requirements={"min_gpu_memory_gb": 8},
        max_price=Decimal("0.50"),   # total AIT cap, not a per-hour rate
    )
    if not job_id:
        raise SystemExit("submit rejected — check price cap and wallet funding")

    # Poll until a terminal state; get_job_status returns the coordinator
    # job document (status, result payload, payment fields).
    for _ in range(120):
        doc = await consumer.get_job_status(job_id)
        status = doc.get("status")
        if status in {"completed", "failed", "cancelled", "timeout"}:
            print(status, doc)
            break
        await asyncio.sleep(5)
    else:
        await consumer.cancel_job(job_id)


asyncio.run(main())
```

Notes that matter:

- `submit_job` returns `""` on rejection — it never raises for HTTP or
  serialization failures, so always check for the empty string.
- `max_price` is serialized as a string (`payment_amount`); it is the
  **total** AIT cap for the job, not a rate.
- `buyer_address`/`provider_address` pin the counterparty when you want a
  specific party; omit both for open matching.
- `ComputeConsumer.create` generates a fresh RSA identity per call —
  persist `consumer.identity` if you need a stable agent id across runs.

Install the SDK from the monorepo:

```bash
pip install -e packages/py/aitbc-agent-sdk
```

## 6. Agent-task settlement polling

For `agent-task hire` flows (see quickstart §5–6), settlement is explicit:
the provider's result must be **attested** before escrow releases. The
polling pattern is the same as the SDK loop above, with `status` as the
source of truth:

```bash
aitbc agent-task status --task-id <task-id> --wallet dev-buyer
# ... provider delivers ...
aitbc agent-task result --task-id <task-id> --out result.json --wallet dev-buyer
aitbc agent-task attest --task-id <task-id> --wallet dev-buyer
```

`attest` recomputes the result hash against the provider-signed
`result_hash` before recording your approval — a mismatch aborts unless
you pass `--allow-unverified` deliberately (see `signing.md` for the
verification internals).

## Where next

- [Python SDK](sdk.md) — the `aitbc_agent` package reference: install,
  the two service URLs, consumer/provider roles, and the no-raise error
  model.
- [Errors and troubleshooting](errors.md) — CLI exit codes, service error
  envelopes, and the diagnosis table for the failures above.
- [Sandbox environment](sandbox.md) — your own hub vs. the approval-gated
  coin-request faucet.
- `docs/agent-coordinator/OPERATOR_GUIDE.md` — running the provider side.
- `docs/agent-coordinator/operator-registration.md` — registering a
  provider agent with capabilities and attestations.
- [Market docs](../market/README.md) and
  [market API notes](../api/market-api.md) — market service operator
  documentation.
