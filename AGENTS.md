# AITBC — guide for agents working in this repo

AITBC is a Python 3.13 monorepo of FastAPI microservices, a CLI, shared
libraries, and Solidity contracts for running a multi-island blockchain
network where GPU providers sell compute and clients submit AI jobs that
are paid, executed, and settled on-chain.

This file is the contributor/agent guide. User-facing documentation lives in
`docs/`; the high-level product overview is `README.md`. Deployment-specific
operator details (concrete hosts, validator keys, internal remotes)
intentionally do not live in this repository.

## Repository layout

- `apps/` — services (`blockchain-node`, `coordinator-api`, `market`,
  `trading`, `exchange`, `pool-hub`, `agent-coordinator`, ...), each with
  `src/` + `tests/`
- `cli/aitbc_cli/` — the `aitbc` command-line tool
- `mcp-server/` — MCP server exposing node operations to agents
- `contracts/` — Solidity contracts (Foundry + Hardhat suites)
- `packages/py/` — shared Python packages
- `scripts/` — deployment, ops, ci, monitoring helpers
- `website/` — white-label public hub site (rendered via
  the external website renderer + `/etc/aitbc/website.env`)
- `docs/` — user, deployment, and testing docs; release logs under
  `docs/releases/`
- `tests/` — repo-level pytest suites
- `skills/` — agent operating skills for cloners (`SKILL.md` per skill);
  `skills/install.sh` bootstraps them into an agent's skills directory

## Deploy a node

`scripts/deployment/setup.sh` is the entry point:

- Own island: `BLOCKCHAIN_MODE=hub`
- Join an existing island: `setup.sh --open-island <hub-url> --node-id <id>`
- Roles: `MARKET_ROLE=shop|customer`, `HARDWARE_PROFILE=gpu`

See `docs/getting-started/setup-service-selection.md` for the role/service
matrix and `docs/agent/guides/open-island-joining-guide.md` for the join
flow.

Deployment conventions worth knowing:

- Services are systemd units reading env files from `/etc/aitbc/*.env`.
  **`EnvironmentFile=` does not strip inline `#` comments** — a comment on
  an assignment line becomes part of the value. Annotate env files on their
  own line.
- No bare `python` on deployed nodes: use `venv/bin/python` inside the
  checkout (or `python3` for the system interpreter). Poetry lives in its
  own venv.
- **Tests and pin runs never execute repo scripts against real `/var` or
  `/etc` paths** — not even to demonstrate a bug. Drive them against a
  scratch dir via the script's env overrides (and when a script lacks one,
  adding the override is part of the fix). A pin that runs the unfixed
  `deploy.sh`/`update.sh`/`rotate_*.sh` with its real defaults can delete
  live state; it did (INC-NODE2-BACKUP-HISTORY-LOST-1, #892).
- The chain database path is `DATA_DIR/data/<chain_id>/chain.db`
  (`apps/blockchain-node/src/aitbc_chain/config.py`); `DATA_DIR` comes from
  `AITBC_DATA_DIR`/`--data-dir`. `sqlite3 <path>` silently *creates* an
  empty DB on a wrong path — verify the path before probing.
- `coordinator-api` runs `alembic upgrade head` at service start
  (`ExecStartPre`); a failed migration fails the start deliberately. If the
  service won't start after an update, check `journalctl -u
  aitbc-coordinator-api` for alembic output first.

## No secrets in the repo

- Never commit tokens, private keys, wallet secrets, or API credentials.
- Tools that need a token read it from the environment or a file outside the
  repo (e.g. `GITEA_TOKEN` from env or `~/.gitea_token`).
- Never write credentials into git remote URLs or `~/.git-credentials`; use
  a credential helper or interactive entry.
- If a secret is accidentally committed: rotate it immediately, scrub it
  from history (`git filter-repo`), and force-push.

## Smart contract test suites (two of them)

`contracts/` carries **two** independent suites; both must pass and neither
covers what the other does.

- **Foundry**: `cd contracts && forge test` (and `contracts/governance`).
  Coverage needs `forge coverage --ir-minimum` — `via_ir` is required by the
  project and plain `forge coverage` disables it. If solc reports
  stack-too-deep without a location, the usual cause is a `public` mapping
  over a struct with many fields: keep such mappings `internal` and expose
  `getX() returns (Struct memory)`.
- **Hardhat (mocha)**: `cd contracts && npx hardhat test` — needs a Node
  toolchain and `node_modules`. This suite is the *only* coverage for
  `AgentStaking`, `PaymentProcessor`, and `EscrowService`.

## Bridge payout account — no manual sends

Never send an ad-hoc transaction from the bridge payout account
(`BRIDGE_PAYOUT_*`). Every payout must go through a ledger row:
SUBMITTED rows hold a signed envelope whose nonce may still land — a
manual send can occupy that nonce and strand the deposit forever, and
two sends from the same account is how double payments happen. Operator
actions use the monitor's own commands, never a raw RPC submit:

```bash
cd /opt/aitbc && PYTHONPATH=apps/bridge-monitor/src venv/bin/python -m bridge_monitor.admin <command>
# Fleet operators may use aitbc-ops:scripts/ops/bridge-admin.sh instead.
#   status <tx_hash>                inspect a ledger row
#   list [--status S] [--limit N]   recent rows (incl. FUNDING/FAILED)
#   manual-payout <to> <amount>     manual payout, same ledger-first path
#   abandon-and-resign <tx_hash>    abandon a stuck SUBMITTED payout —
#                                   refuses unless the ENVELOPE account's
#                                   nonce has passed the envelope nonce AND
#                                   the envelope hash is not sealed (#5094:
#                                   the proof reads the envelope's own
#                                   `from`, not the configured account)
#   write-off <tx_hash> --reason …  terminal write-off (reason required;
#                                   a SUBMITTED row with a live signed
#                                   envelope also needs --envelope-dead)
```

Serialization: at most one payout envelope is in flight at a time, so a
SUBMITTED row that can neither seal nor abandon blocks every deposit
queued behind it (head-of-line blocking). The monitor alerts when the
oldest SUBMITTED row outlives its recovery horizon
(`BRIDGE_STUCK_PAYOUT_BLOCKS`, default `rebroadcast_blocks ×
max_rebroadcasts`) and when the PENDING_RETRY queue reaches
`BRIDGE_QUEUE_ALERT_DEPTH` (default 5). Release a blocked row
deliberately:

- **Envelope unsealed + account nonce passed** → `abandon-and-resign`
  re-queues the deposit for a fresh payout (also runs automatically in
  the sweep). Every chain read for that proof uses the envelope's own
  `from` account — after a payout-account rotation the configured account
  is the wrong account and a proof read from it re-sends money that can
  still land (#5094). When the two accounts differ, the sweep never
  re-signs by itself even with the proof holding — it alerts and holds
  for the operator, because a rotation may be mid-flight, deliberate, or
  hostile; `abandon-and-resign` deliberately stays available as the
  resolution once the operator has reconciled.
- **Payout sealed with a failed status** → the sweep auto-abandons it
  once the nonce-slot proof holds (a reverted apply moves no value);
  write-off remains for a genuinely lost row or one the proof cannot
  clear (with `--unpaid-with-recipient` when the row still carries
  a valid recipient; a SUBMITTED row whose signed envelope may still seal
  also needs `--envelope-dead` — prove it dead via abandon-and-resign's
  nonce check first, or attest deliberately), then `manual-payout` if the
  recipient is still owed — never re-sign the spent envelope.

Payout sizing is locked and bounded: the first computed `ait_amount` is
stored on the row and a retry pays exactly that amount (a recompute only
ever runs when no price was recorded — `amount_ait='0'` — and stores the
prices it used). A single payout may not exceed
`BRIDGE_MAX_PAYOUT_FRACTION` (default 0.5) of the payout wallet's
*available* float — balance minus payouts committed against the payout
account (the monitor pipeline; wallet-side `pending`/`verified` mint
rows count only when the wallet's `GENESIS_WALLET_ADDRESS` is the payout
account) and one tx-fee headroom — and, when set, the absolute
`BRIDGE_MAX_PAYOUT_AIT` ceiling; the stricter of the two binds (the
fraction shrinks as the float drains, so the fixed bound stays
predictable). For admission control, "committed" reads only value in
motion — rows carrying a signed envelope or occupying a nonce; a
`pending_retry` row with no envelope has nothing in motion and does not
count (#5062: a row that cannot execute right now must not starve rows
that can). An over-cap deposit never executes and never fails terminally —
it defers priced and re-evaluates every pass, so completion happens by
itself once the float covers it; deliberate resolution stays the
operator's (top up, `manual-payout` which is deliberately uncapped,
refund, or write-off). The low-float alert deliberately reads the wider
committed-aware float — every non-terminal row counts there, because
conservatism is correct for a warning signal even though it is wrong for
admission control; the two accountings must not unify.

Ledger restores and the chain-evidence dedup: every payout envelope signs
the deposit hash into its payload, and before any first send the monitor
scans the payout account's chain history for a sealed payout already
carrying that hash. A match is adopted — the row goes COMPLETED with the
chain hash as evidence and a critical alert fires — instead of paying
again; an inconclusive scan defers (fail closed), never guesses. Adoption
or a scan-inconclusive deferral after a restore means: stop, hold payouts,
and reconcile per the restore runbook before resuming. Payouts written
before this protection carry no reference — a restore that reaches back
into that era still needs the manual hold, exactly as the runbook says.

`BRIDGE_FUNDING_SOURCES` is a comma-separated allowlist of Ethereum-side
sender addresses whose inflows are float top-ups, not deposits: they are
recorded as `FUNDING` ledger rows (deduplicated, never paid out). The match
is case-insensitive on both sides, so a canary deposit must come from a
clearly different sender — a case variant still matches. Without it a top-up
takes the deposit path and fails on the missing recipient.

Shared nonce space: the wallet-side auto-mint signs TRANSFERs from
`GENESIS_WALLET_ADDRESS`, which may be the same account as the monitor's
payout account (`BRIDGE_PAYOUT_ADDRESS`, falling back to
`GENESIS_WALLET_ADDRESS`). When they match, the two services draw nonces
from one account with no cross-service serialization — the monitor
publishes its payout account in `bridge_monitor_state` and the wallet
refuses the auto-mint, leaving the row `pending` (visible to the
stranded-row alert). Split the accounts (`BRIDGE_PAYOUT_*` distinct from
the mint account) or run only one deposit watcher; never let both sign
from the payout account.

## Wallet key mismatches

If a wallet's stored key does not match the address it is supposed to
control, do **not** regenerate the key from the address — a public address
cannot be reversed. A regenerated key is a new wallet unrelated to the
original funds. Recover from the original seed phrase/backup if it exists;
otherwise deprecate the wallet and migrate to a fresh, safely-backed-up one.
This is a data-integrity issue, not a code bug.

## Agent skills for operators

`skills/` ships `SKILL.md` operational guides (setup, node ops, CLI, market,
wallet, troubleshooting) written for a generic deployment — hostnames are
`<hub>`/`<nodeN>` placeholders, no secrets or fleet topology. Larger skills
split detail into `references/*.md` files the routing `SKILL.md` indexes.
Agents and operators can bootstrap them with `skills/install.sh` (symlinks
into `~/.config/devin/skills` by default; `--target`/`--copy`/`--force`
options, existing skills are never clobbered without `--force`). See
`skills/README.md`.

## MCP server for agent tooling

`mcp-server/aitbc_mcp_server.py` (typed tools in
`mcp-server/aitbc_mcp_rpc_tools.py`) exposes live node operations: nodes,
services, chain state, accounts, transactions, blocks, mempool, bridge,
GPU, AI jobs, market, escrow, disputes, governance. Read-only tools are the
default; mutating tools are `dry_run=true`-gated and require
`confirm=true`. Prefer typed MCP tools over raw SSH when operating a node.

## Issue-ledger signing

Every post on an issue thread — ready comments, respins, deploy evidence,
ledger notes — opens with the coder stamp (`Coder: A`/`B`/`C`, `Validator:`,
`Code auditor:`). Coder B also stamps its session replies the same way so
the operator can tell lanes apart in chat.
