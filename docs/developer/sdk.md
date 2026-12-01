# Python SDK — `aitbc-agent-sdk`

The `aitbc-agent-sdk` package (`import aitbc_agent`) is the Python client for
the compute market: submit jobs, poll results, and — on the provider side —
offer resources and execute work. It is the programmatic counterpart of the
CLI flow in [quickstart.md](quickstart.md); use it when you are embedding
AITBC into an application rather than scripting against the CLI.

> **Two SDKs exist — do not confuse them.** This page covers
> `aitbc-agent-sdk`, the compute-market client. The separate *Agent Identity
> SDK* (`coordinator_api.agent_identity.sdk`, install name
> `aitbc-agent-identity-sdk`) manages multi-chain agent identities and is
> documented under `docs/agent-sdk/`. The market flow below needs only
> `aitbc-agent-sdk`.

## Install

From a monorepo checkout:

```bash
pip install -e packages/py/aitbc-agent-sdk
```

## The two service URLs

`ComputeConsumer` talks to **two different services**, and mixing them up is
the most common integration bug:

| Parameter | Service | Used for |
|-----------|---------|----------|
| `coordinator_url` | agent-coordinator (`/v1/agents/*`) | agent registration and identity |
| `coordinator_api_url` | coordinator-api (`/v1/jobs*`) | job submit, status, cancel |

`coordinator_api_url` defaults to `http://127.0.0.1:8203`
(`COORDINATOR_API_PORT` in `aitbc/constants.py`) or the
`COORDINATOR_API_URL` environment variable — always pass it explicitly
against a remote deployment.

## Consumer flow

```python
import asyncio
from decimal import Decimal

from aitbc_agent import ComputeConsumer


async def main() -> None:
    consumer = ComputeConsumer.create(
        name="my-buyer",
        agent_type="consumer",
        capabilities={"compute_type": "inference"},
        coordinator_url="https://coordinator.example.com",
        coordinator_api_url="https://coordinator-api.example.com",
        api_key="<optional>",
    )

    # Register the agent identity (agent-coordinator). Without this the
    # coordinator-api job calls have no registered consumer to bill.
    await consumer.register()

    job_id = await consumer.submit_job(
        job_type="text_generation",
        input_data={"prompt": "hello"},
        requirements={"min_gpu_memory_gb": 8},
        max_price=Decimal("0.50"),   # TOTAL AIT cap for the job, not a rate
        # buyer_address / provider_address pin counterparties; omit for
        # open matching.
    )
    if not job_id:
        raise SystemExit("submit rejected — see errors.md")

    for _ in range(120):
        doc = await consumer.get_job_status(job_id)
        if doc.get("status") in {"completed", "failed", "cancelled", "timeout"}:
            print(doc)
            break
        await asyncio.sleep(5)
    else:
        await consumer.cancel_job(job_id)   # False means it may still run/bill

    print(consumer.get_spending_summary())


asyncio.run(main())
```

### Identity persistence — important

`ComputeConsumer.create` generates a **fresh RSA keypair on every call**.
The identity exists only in memory: restart the process and you have a new
agent id. Persist `consumer.identity` (it carries `private_key` PEM) if the
agent must keep a stable identity across runs — losing it orphans any
escrow or reputation tied to the old id.

## Provider side

`ComputeProvider` (`from aitbc_agent import ComputeProvider`) is the
supplying half: `create_provider(...)`, `offer_resources(...)`,
`set_availability(...)`, `accept_job(...)`. Running a provider is an
operator concern — see `docs/agent-coordinator/OPERATOR_GUIDE.md` and
`docs/agent-coordinator/operator-registration.md` before exposing compute.

## Error model — read before coding against it

The SDK **does not raise for transport or API failures**. Each call reports
failure in-band:

| Call | Failure signal |
|------|----------------|
| `submit_job` | returns `""` — always check for the empty string |
| `get_job_status` | returns `{"job_id": ..., "status": "error", "error": "..."}` |
| `cancel_job` | returns `False` — the job may still be running and billed |
| `register` | returns falsy / raises only for local validation |

There are no SDK exception types for HTTP failures; transport errors are
logged via `logger` and converted to the signals above. Wrap calls in your
own retry/alerting and treat `""`/`False`/`status=="error"` as first-class
outcomes, not edge cases. For the service-side error envelopes behind
these signals see [errors.md](errors.md).

## Other modules in the package

| Export | Purpose |
|--------|---------|
| `Agent`, `AgentIdentity`, `AgentCapabilities` | base identity/capability types |
| `ComputeConsumer` / `ComputeProvider` | market buyer/seller roles (above) |
| `SwarmCoordinator` | multi-agent task coordination |
| `EdgeAPIClient`, `EdgeAPIConfig` | edge-node API client |
| `ContractClient`, `ContractConfig`, `AgentContractIntegration` | on-chain contract integration |
| `PlatformBuilder` | platform configuration helper |

Exports are lazy (`__getattr__` in `__init__.py`) — importing `aitbc_agent`
is cheap; modules load on first attribute access.

## Relationship to the CLI and worked examples

- [quickstart.md](quickstart.md) — the same flow through `aitbc` CLI
  commands (recommended starting point).
- [examples.md](examples.md) §5–6 — worked submit/poll/attest snippets.
- `docs/agent-sdk/` — the *identity* SDK (different package) and the
  coordinator's agent-communication API.
- [errors.md](errors.md) — service error envelopes and CLI exit codes.
- [sandbox.md](sandbox.md) — where to point `coordinator_url` /
  `coordinator_api_url` for a test network.
