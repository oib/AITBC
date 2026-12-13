# Scenario player guide (fleet)

**Audience:** Operator and `owner/player` sessions replaying numbered plays on the live fleet.
**Last updated:** 2026-12-03

## What lives where

| Layer | Location | Role |
|-------|----------|------|
| **Playbooks (this repo)** | `docs/scenarios/NN_<slug>.md` | Canonical CLI steps — commit via git on `main` |
| **Ops router (IDE staging)** | `~/windsurf/aitbc/scenarios/` on the operator IDE | `INDEX.md`, `spend-table.md`, `runs/`, `evidence/`, `PLAYER-PLAY-RULES.md` |
| **Ledger** | Gitea milestone `scenarios`, issues **#2006–#2086**, **#2370** | Evidence comments, defects, blockers — sign **`Player:`** |

Do **not** copy playbook prose into staging; link paths instead.

## Before you run anything

1. **Tooling order** — run playbook steps through the `aitbc` CLI (on-node or automation MCP), not ad-hoc HTTP scripts.
2. Staging **PLAYER-PLAY-RULES.md** — strict mint, fund/spend standing go.
3. Staging **INDEX.md** — issue #, doc file, marathon status.
4. Staging **spend-table.md** — before paid legs.
5. Preflight: equal chain heads; know your node (**node0** customer/paid, **node2** shop, **hub** coordinator/exchange/workflows).

## Execution loop

1. Playbook under `docs/scenarios/`.
2. Optional per-leg checklist (staging): `scenarios/legs/NN_*.md`.
3. Run steps with `/opt/aitbc/venv/bin/aitbc` on the correct host.
4. Drop artifacts in staging `scenarios/evidence/<tag>/`.
5. Ledger the scenario issue on Gitea (`Player:` comments).
6. Mint findings same turn (`Refs SCENARIO-NN` in body); blockers → `owner/player` + `state/held`.
7. Append staging `scenarios/runs/<date>-<round>.md`; end-of-round alert sweep on hub.

## Marathon register

Full-wave pass/fail lives in staging **`scenarios/runs/`**, not long table cells in `INDEX.md`. As of 2026-12-03 the register is **79/79 PASS** (`runs/2026-12-03-player-round.md` in staging).

## Auth pitfalls (live fleet)

- **`agent get-identity`**: use the string **`agent_id`** from `register-identity`, not the numeric `identity_id` (e.g. `--agent-id 1` → RPC 404). See scenario **10**, step 6.
- **`agent-msg ping`**: WebSocket needs an **agent-bound JWT**. Use `--wallet` (with `--password-file` if needed) for a wallet tied to a registered agent. A bare ping without auth fails fast with JWT guidance (#2981). See scenario **04**, step 7.
- **`workflow list` / `run`**: coordinator workflows are **admin-gated**. `aitbc auth status` must show `admin@default` with **`role=admin`** before list/dry-run. See scenario **66**. Storing a non-admin JWT in the `admin` credential slot returns HTTP 403.
- **`agent-task hire` (S54)**: buyer on **node0**, coordinator on **hub**, executor on **node2**; set `AITBC_COORDINATOR_URL` to hub https. Buyer needs **64-char user `API_KEY`** in `/etc/aitbc/aitbc-market.env`. Minimum **`--timeout 900`**. Timeout play: stop `aitbc-miner` on shop — loopback `agent-comm register` endpoints return **422**.
- **`dashboard shop` (S34)**: on **node2**, use the provisioned miner service key (read automatically from the miner env/unit). `auth login` with the miner wallet stores only a client JWT unless the coordinator admin allowlist applies, and storing it in a `miner` slot does not make it miner-tier.
- **`dispute vote` (S55)**: cast each arbitrator vote on the host that holds that wallet; from remote hosts use **`--node-url`** to the filer's public RPC, not loopback on node0.

## Editing playbooks

Use a detached git worktree; conventional commits with `Refs #n` when pushing. Staging-only notes stay under `~/windsurf/aitbc/scenarios/`.

## See also

- [`README.md`](./README.md) — scenario catalog
- [`_TEMPLATE.md`](./_TEMPLATE.md) — new numbered play
