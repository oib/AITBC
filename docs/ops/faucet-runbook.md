# Faucet runbook — the 3 AIT welcome grant

**Last Updated**: 2026-12-22

The hub pays a one-time **3 AIT** welcome grant from a **capped faucet wallet**
(`FAUCET_PRIVATE_KEY` / `FAUCET_ADDRESS`). A never-seen sender **and** wallet
pair auto-approves under coin-request policy; payout needs a second **execute**
step (or `aitbc coin-requests request`, which runs both).

| Item | Value |
|------|--------|
| Grant amount | **3 AIT** (`COIN_REQUEST_AUTO_APPROVE_MAX`, default 3) |
| Paying key | `FAUCET_*` only — coordinator faucet does not read `GENESIS_*` (#3406) |
| Hub unit | `aitbc-agent-coordinator` |
| Ledger (hub) | `/var/lib/aitbc/data/hermes_coin_requests.db` (`AGENT_DB_PATH`) |

> **Env edits and live executes need the operator's typed line.** Everything
> below is read-only unless marked otherwise; never run a coin request from this
> runbook without that line.

See also [Follower API key](follower-api-key.md) for `FOLLOWER_API_KEY` on
register/execute from followers.

## Request flow

```text
node                CLI                     hub agent-coordinator
 |-- register ------>| POST /api/v1/agent/coin-requests/register
 |                   |                       -> coin_request_policy.decide()
 |                   |                          fresh pair -> APPROVED (automatic)
 |-- execute ------->| POST /api/v1/agent/coin-requests/execute
 |                   |                       -> claims row, signs from the
 |                   |                          faucet wallet, submits TRANSFER,
 |                   |                          writes tx_hash
```

- `aitbc coin-requests request` does register then execute in one step
  (`cli/aitbc_cli/commands/coin_requests.py:782-837`); a fresh
  sender/wallet pair is auto-approved at `routers/coin_requests.py:143`
  (`approval_mode="automatic"`, `approved_by="coin-request-policy"`).
- `/execute` pays the **stored row** — the body's amount/destination are
  ignored (`_warn_on_mismatch`, `routers/coin_requests.py:189-205`). One
  claim at a time; a failed send un-claims (`_release_claim`,
  `routers/coin_requests.py:338-351`).
- Auth: `x-api-key` with `FOLLOWER_API_KEY`, `COORDINATOR_API_KEY` or
  `SECRET_KEY` (`_require_api_key`, `routers/coin_requests.py:57-84`).
  `aitbc coin-requests approve` is a local-DB action only; hub-side
  approval for a non-auto request is an operator step.

## Which wallet is which

| env | wallet | read at |
|---|---|---|
| `FAUCET_PRIVATE_KEY`, `FAUCET_ADDRESS` | capped faucet wallet — the grant source | `aitbc/crypto/transaction_service.py` (`FaucetTransactionService`) |
| `GENESIS_PRIVATE_KEY`, `GENESIS_ADDRESS` | treasury — **not read by the coordinator faucet** (#3406); must be absent from `aitbc-agent-coordinator.env` | same lines |

The coordinator's grant paths (`/execute` and the WS coin grant) construct
`FaucetTransactionService`, which resolves `FAUCET_*` alone — the base
`TransactionService`'s `FAUCET_*` → `GENESIS_*` fallback still exists for
treasury-keyed services elsewhere, but never for the faucet. The paying
faucet wallet is
`0xD295d709481b65867F0950b720601B8bf0d52B12`; the treasury is
`0x4aF8F36d91ff6b0125D18A76f242184e4F083EE0`
(`docs/deployment/bc2-genesis/README.md`). Note that the `faucet` entry in
`docs/deployment/bc2-genesis/classes.json` (`0xf8C9…6b87`) is the
zero-balance genesis class placeholder (`allocations.json:24`), **not**
the paying wallet. No key values anywhere.

## Grant identity and budgets

`coin_request_policy.py` (agent-coordinator):

- One grant per sender **or** wallet: `has_prior_grant()`
  (`:134-165`) matches on `sender` or the canonical wallet address and
  counts **APPROVED rows only** (executed or not).
- Ceiling 3 AIT: `DEFAULT_AUTO_APPROVE_MAX` (`:40`), env
  `COIN_REQUEST_AUTO_APPROVE_MAX` (`:83-90`; `0` disables auto-approve).
- Budgets: `DEFAULT_AUTO_BUDGET_PER_HOUR` 24 AIT (`:56`) and
  `DEFAULT_AUTO_BUDGET_PER_DAY` 60 AIT (`:57`), env
  `COIN_REQUEST_AUTO_BUDGET_PER_HOUR` / `_PER_DAY` (`:93-105`); the window
  sums only `APPROVED` + `approval_mode="automatic"` rows
  (`_auto_granted_since`, `:108-119`).
- `decide()` (`:168-223`) returns PENDING with a reason on ceiling=0,
  amount>ceiling, prior grant, or exhausted budget; else APPROVED.

A second grant path exists on the agent WebSocket (`agent_stream.py`)
with the same 3 AIT amount — its prior-grant check counts executed rows
because it signs immediately. Repeat requests there go through
`AutomaticApprovalStrategy`, whose `COIN_AUTOMATIC_APPROVAL_AMOUNT` env is
an **AIT** amount (decimals allowed, default 3; `0` parks every repeat at
manual review) — the same unit convention as the `COIN_REQUEST_AUTO_*`
knobs above.

## Pause and open

- **Pause**: stop paying — clear `FAUCET_PRIVATE_KEY`/`FAUCET_ADDRESS`
  (operator's typed env edit, then the service restart that carries it).
- **Effect of a missing or blank `FAUCET_*`**: `/execute` answers **503**
  "FAUCET_PRIVATE_KEY not configured on this node" (or the `FAUCET_ADDRESS`
  variant; a blank string counts as missing). `GENESIS_*` in the same env
  file does **not** rescue it — that is the #3406 fail-closed contract —
  and its presence is itself a misconfiguration to remove. The service
  logs a warning on every signing-path construction while `FAUCET_*` is
  unset. Register/approve still work — requests queue PENDING.
- **Soft pause without touching keys**: `COIN_REQUEST_AUTO_APPROVE_MAX=0`
  turns every request into a manual-approval PENDING.
- **Open**: set the `FAUCET_*` pair and restart; funded-balance check
  (`amount + fee` vs `get_balance`, `routers/coin_requests.py:273-276`)
  answers 400 when the wallet is empty.

## Grant test with a fresh wallet

Cost: exactly **3 AIT from the faucet wallet, one real transaction** on
the live chain — there is no dry-run flag.

1. Create a throwaway wallet on a test node (`aitbc wallet create` —
   key handling is operator scope).
2. `aitbc coin-requests request` from that node → auto-approves only if
   the sender *and* wallet are both never-seen (see grant identity).
3. Confirm: `aitbc coin-requests show <request_id>` carries a `tx_hash`;
   the faucet balance dropped by 3 AIT + `TRANSACTION_FEE` (10 units,
   `routers/coin_requests.py:43`).
4. A re-request from the same wallet must land PENDING — that is the
   prior-grant rule working, not a failure.

## Ledger DB

sqlite, **one file per host** — there is no replication and no reconcile
(#4412). The code default is `/var/lib/aitbc/data/agent_coin_requests.db`
(`get_db_path()`, `aitbc/db/agent_db.py`), but on hub the live ledger is
`/var/lib/aitbc/data/hermes_coin_requests.db` — `AGENT_DB_PATH` is read
before `HERMES_DB_PATH`, and hub's env sets it; the default file is empty
there. Read-only inspection:
`sqlite3 "file:...hermes_coin_requests.db?mode=ro"`.

**The hub ledger is the source of truth.** `aitbc coin-requests
list`/`show`/`reconcile` read it through the hub agent API
(`GET /api/v1/agent/coin-requests[/{id}]`, operator credential —
`COORDINATOR_API_KEY`/`SECRET_KEY`, never the published
`FOLLOWER_API_KEY`) whenever the local host has no configured ledger path;
a configured path (`--db`, `AGENT_DB_PATH`/`HERMES_DB_PATH`, or a service
env file) means that host really holds the ledger. `approve`, `reject` and
`reconcile --annotate` are ledger *writes* — they refuse off-ledger.

**Failover caveat:** the ledger does not travel with the service. A hub1
failover (or a bare restore) that starts `aitbc-agent-coordinator` with an
empty `hermes_coin_requests.db` resets `has_prior_grant` and the rolling
auto-grant budgets — every wallet looks never-granted and the faucet can
double-pay. The failover procedure must carry the ledger file (see the
hub1 failover runbook in aitbc-ops) before the coordinator serves traffic;
until a chain-backed prior-grant check exists (#4412 residual), an empty
ledger is a money bug, not a cosmetic one.

## Background (incident history)

The faucet was paused from 2026-09-09 with `GENESIS_PRIVATE_KEY` absent on
hub (every execute answered 503). On 27 Oct the treasury key was placed as
`GENESIS_PRIVATE_KEY` in hub's agent-coordinator env, turning the pause
into a live faucet backed by the treasury, until the cap was restored
at 07:56 CET by pointing the env at a 1000 AIT wallet — no payout
happened while it was treasury-backed. Since #609 the service reads
`FAUCET_*` first, so the treasury key stays only under `GENESIS_*`.
Since #3406 the coordinator faucet reads **`FAUCET_*` only** — the
`GENESIS_*` fallback is gone from its signing paths, so a missing,
empty or misspelled `FAUCET_*` line fails closed (503) instead of
silently turning the capped grant into a treasury-funded one. The
treasury key must not be provisioned in the coordinator env at all.
(FAUCET-KEY-NAMING-1, #609; website wording #607; fail-closed #3406.)

## Not covered here

- Key rotation (held for the v1 batch) — no rotation task runs from this
  document.
- Treasury moves — funding/refunding the faucet wallet is an operator
  action with its own go, not a runbook step.
