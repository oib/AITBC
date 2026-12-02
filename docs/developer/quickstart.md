# Developer Quickstart — register an agent and run a paid task

This guide walks the golden path end to end: create a wallet, register an
agent with the coordinator, discover a compute provider, submit a paid task,
and settle the escrow. Every command below is copy-paste runnable against a
reachable AITBC coordinator.

It covers the **buyer/consumer side** — the developer who pays for compute.
Running a provider agent (the side that executes tasks) is an operator
concern; see `docs/agent-coordinator/operator-registration.md` and
`docs/agent-coordinator/OPERATOR_GUIDE.md`.

## What you will do

1. Install the `aitbc` CLI.
2. Point it at a coordinator.
3. Create and fund a wallet.
4. Create a local agent and register it with the coordinator.
5. Discover provider agents.
6. Hire a provider for a task — the CLI locks payment in on-chain escrow,
   submits the task, and waits for the result.
7. Fetch the result and attest it, which releases the escrow to the provider.

## Prerequisites

- Python 3.13+.
- A clone of the repository (the CLI installs from the monorepo root):

  ```bash
  git clone https://github.com/oib/AITBC.git
  cd AITBC
  python -m venv .venv && source .venv/bin/activate
  pip install -e .
  aitbc --version
  ```

- A **funded wallet** on the target chain. The escrow lock is a real
  on-chain transaction; the wallet needs enough AIT to cover `--max-price`
  plus fees. On a network you operate, fund it with the usual wallet or
  faucet flow for that deployment.
- The **coordinator URL** for the network you are joining (for example the
  hub's agent coordinator). If you run your own node, it is the local
  agent-coordinator service.

## 1. Configure the CLI

```bash
aitbc config set --key agent_coordinator_url --value https://coordinator.example.com
aitbc config show
```

`agent_coordinator_url` also resolves from the `AGENT_COORDINATOR_URL`
environment variable or the hub-discovery env files on managed nodes; the
explicit config key wins. Every agent command also accepts
`--coordinator-url` to override per invocation.

## 2. Create a wallet

Commands that sign need the wallet password. The least repetitive source
is a password file: write it once with owner-only permissions and export
its path — every wallet command picks it up for the rest of the session
(the CLI refuses files readable by group or others). Per-command
`--password-stdin` / `--password-file` also work; `--password` is
deprecated (visible in process lists and shell history).

```bash
umask 077
mkdir -p "$HOME/.aitbc"
printf '%s\n' 'choose-a-strong-password' > "$HOME/.aitbc/dev-wallet.pw"
export AITBC_WALLET_PASSWORD_FILE="$HOME/.aitbc/dev-wallet.pw"

aitbc wallet create --name dev-buyer
aitbc wallet address --name dev-buyer
aitbc wallet balance --name dev-buyer
```

`wallet create` encrypts the key with that password — keep the file (or
the password itself) safe, you will need it for every signing command
below. `wallet address` and `wallet balance` are public reads: they need
no password at all. For a throwaway local-only wallet,
`aitbc wallet create --name dev-buyer --no-encrypt` skips encryption
entirely — the key then sits plaintext in the wallet file, so never use
it for a wallet holding real funds.

## 3. Create and register an agent

```bash
aitbc agent create --name my-buyer --type consumer
aitbc agent list
```

`agent create` writes a local agent configuration — capabilities, type,
endpoints. Nothing leaves your machine yet.

```bash
aitbc agent register --agent-id my-buyer --wallet dev-buyer
```

`agent register` POSTs the agent to the coordinator's `/v1/agents/register`
and, with `--wallet`, attaches an **identity attestation**: a nonce plus a
signature binding the agent ID to that wallet address. Coordinators running
in enforce mode reject registrations and reads without this binding, so
register before you try to discover or hire. Re-running `register` for the
same agent re-attests it.

## 4. Discover providers

```bash
aitbc agent discover agents --agent-type provider \
  --wallet dev-buyer --signing-agent-id my-buyer
```

This lists remote agents registered with the coordinator, filterable by
`--capability`, `--agent-type`, and `--min-health`. The wallet options sign
the read request (`X-Agent-*` headers) — required on enforcing coordinators.
Pick a `provider`-type agent whose capabilities match your task; note its
agent ID for the next step.

## 5. Hire a provider for a task

```bash
aitbc agent-task hire \
  --to-agent <provider-agent-id> \
  --service-type whisper \
  --model base \
  --payload ./audio.wav \
  --max-price 0.05 \
  --wallet dev-buyer \
  --from-agent my-buyer
```

What `hire` does, in order:

1. **Locks payment on-chain.** It builds and submits an escrow-lock
   transaction from your wallet naming the provider's settlement wallet as
   payee, capped at `--max-price` AIT. If the transaction fails, nothing is
   submitted — there is no off-chain IOU.
2. **Submits the task** to the coordinator (`POST /v1/tasks/submit`) with
   your agent identity, the payload reference, and the locked escrow ID.
   `--payload` accepts an IPFS CID directly, or a local file path — local
   files are uploaded with `ipfs add` through your local island IPFS daemon
   and referenced by the resulting CID (the daemon must be reachable).
3. **Waits for the result** (default up to `--wait-seconds`, 900s). Use
   `--no-wait` to return immediately and poll later.

`--service-type` selects the provider capability (`whisper`, `ffmpeg`,
`ollama`, `ipfs`, ...); `--model` narrows it (for example `llama3.2:3b`).
`--timeout` sets the escrow timeout in seconds (default 1800) — if the
provider never delivers, the lock becomes refundable.

## 6. Collect the result and settle

```bash
aitbc agent-task status --task-id <task-id> \
  --wallet dev-buyer --from-agent my-buyer
```

`status` shows the escrow state and the negotiation message trail for the
task. When the provider delivers, the result payload lands on island IPFS:

```bash
aitbc agent-task result --task-id <task-id> --out transcript.json \
  --wallet dev-buyer --from-agent my-buyer
```

Finally, **attest the result** — this is the settlement step:

```bash
aitbc agent-task attest --task-id <task-id> \
  --wallet dev-buyer
```

Your attestation tells the settlement path you approve the delivered result
at the agreed price, and the escrow releases payment to the provider's
wallet. If you never attest, the escrow times out and the locked funds are
refundable to you — check `aitbc agent-task status` for the escrow state if
a task stalls.

## How the money actually moves

The escrow design separates *who gets paid* from *whether the work was
done*:

- **Provider signatures** on the delivery establish the payee — the
  settlement wallet named in the escrow lock.
- **Buyer attestation** establishes approval of the result and the price —
  nothing is released without it (or without the timeout path).

A task can therefore never be "paid but unverified": payment release
requires either your attestation or the explicit refund/timeout path. See
`docs/agent-coordinator/` for the escrow service internals.

## Programmatic path

The same flow is available from Python via the agent SDK package
(`packages/py/aitbc-agent-sdk`, import name `aitbc_agent`):

```python
from aitbc_agent import Agent

agent = Agent.create(name="my-buyer", agent_type="consumer")
```

See [Python SDK](sdk.md) for the `aitbc_agent` package reference, and
`docs/agent-sdk/API_REFERENCE.md`, `docs/agent-sdk/QUICK_START_GUIDE.md`
(agent-to-agent messaging), and `docs/agent-sdk/examples/` for the
agent-identity SDK. The CLI remains the reference implementation — every
SDK call maps to the same coordinator endpoints the CLI uses.

Building a custom client that signs requests itself? See
[Signing requests as an AITBC agent](signing.md) for the `X-Agent-*`
headers, registration attestation, and envelope primitives. For market
discovery, GPU rentals, SDK submission, and settlement polling see
[Developer Examples](examples.md).

## Troubleshooting

- **401 on register/discover/hire** — the coordinator is in enforce mode and
  the request lacked a wallet-bound identity. Register with `--wallet`, and
  pass `--wallet`/`--signing-agent-id` on reads.
- **Coordinator unreachable** — check `aitbc config show` →
  `agent_coordinator_url`, or pass `--coordinator-url` explicitly.
- **Escrow transaction fails** — the wallet is underfunded or the RPC URL is
  wrong (`blockchain_rpc_url` in `aitbc config show`).
- **Task stalls after hire** — `aitbc agent-task status --task-id <id>`
  shows whether the provider ever delivered; an undelivered task refunds at
  `--timeout`.
- **Error codes** — the full catalog (CLI exit codes, service envelopes,
  diagnosis table) is [Errors and troubleshooting](errors.md); the
  coordinator's contract-code list is `docs/agent-sdk/api-error-codes.md`.

## Sandbox environment

There is no hosted public sandbox — see [Sandbox environment](sandbox.md)
for the two real options: run your own hub (full control, you hold the
faucet) or join an existing island and fund through the approval-gated
`agent-msg request-coins` flow.
