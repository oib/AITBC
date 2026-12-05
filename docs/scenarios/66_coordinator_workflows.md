# Coordinator Workflows

**Level**: Intermediate
**Prerequisites**: Scenario 10 Agent SDK Identity, Scenario 34 Hub↔Customer Node End-to-End
**Estimated Time**: 15 minutes
**Last Updated**: 2026-12-03
**Version**: 1.1

**Legs**: 4

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Coordinator Workflows

---

## See Also

- **Previous Scenario**: [Simulated Workloads](./65_simulate_workloads.md)
- **Next Scenario**: [DAO Grants](./67_dao_grants.md)
- **Feature Documentation**: `cli/aitbc_cli/commands/workflow.py`

---

## Scenario Overview

> **Live vs. simulated:** `aitbc workflow` calls the coordinator's
> `/v1/agents/workflows/*` endpoints using the configured coordinator URL
> and stored auth headers. `workflow run --dry-run` is the only path that
> does not execute — it still resolves the workflow name via the
> coordinator, then prints the request it would send. When the coordinator
> is unreachable, the commands error out — no simulated fallback.

This scenario covers the `aitbc workflow` group: listing registered
workflows, dry-running and executing one, polling status, and stopping a
run.

### Use Case

An operator runs a named coordinator workflow (e.g. `gpu-market`,
`ai-job-processing`) with a small YAML input file, then monitors and, if
needed, stops the execution.

### What You'll Learn

- `workflow list` — workflows registered on the coordinator
- `workflow run` — `--dry-run` first, then real execution with `--config`
- `workflow status` / `workflow stop` — execution lifecycle

---

## Prerequisites

- Coordinator reachable and an **admin-role** credential. Every
  `/v1/agents/workflows/*` and `/v1/agents/executions/*` endpoint is
  `AdminDep`-gated server-side, so a plain `aitbc auth login` client JWT
  gets `HTTP 403 {"detail":"Role required"}` on `list`, `status`, `run`,
  and `stop` alike. Store an admin login with
  `aitbc auth login --credential-name admin` (the CLI prefers the `admin`
  slot and falls back to `client`), pass `--api-key`, or set
  `COORDINATOR_API_KEY` to an admin JWT. The CLI names this gate
  explicitly on a 403 instead of surfacing the bare server detail.
- A workflow name known to the coordinator (see `workflow list`)
- After login, **`aitbc auth status`** must show `admin@default` with **`role=admin`**. If the slot shows `role=client`, workflow `list`/`run` return HTTP 403 even though the credential name is `admin` — re-login with a coordinator-admin wallet or API key (see troubleshooting).

---

## Steps

### 0. Verify admin credential (hub)

```bash
aitbc auth status
```

Confirm `admin@default` lists **`role=admin`** before continuing.

### 1. List workflows

```bash
aitbc workflow list
aitbc workflow list --format json
```

**Expected output:** the coordinator's registered workflow names and
states.

### 2. Dry-run

```bash
aitbc workflow run --workflow-name gpu-market --dry-run
```

Prints what would execute — resolves the workflow name against the
coordinator's registry, then echoes the `POST …/execute` request and
payload without sending it. No execution, no spend.

### 3. Execute (write — coordinator-side execution)

```bash
cat > /tmp/workflow.yaml <<'EOF'
region: eu
max_price: 100
EOF
aitbc workflow run --workflow-name gpu-market --config /tmp/workflow.yaml
```

Posts `{workflow_id, inputs}` to `/v1/agents/workflows/<name>/execute` and
returns an `execution_id`. What the workflow then does (jobs, offers,
messages) depends on its definition — treat every real `run` as a write;
on a live island it needs the operator's line.

### 4. Status and stop

`workflow run` prints an `execution_id` — `status` takes **only** that id
(no `--workflow-name`):

```bash
aitbc workflow status --execution-id <execution_id>
```

`aitbc workflow stop` needs **both** the workflow name and the execution id —
a write; not played on a workflow the operator did not start:

```bash
aitbc workflow stop --workflow-name gpu-market --execution-id <execution_id>
```

---

## Cost Table

| Step | Spend |
|---|---|
| `list`, `status`, `run --dry-run` | 0 AIT |
| `run` (real), `stop` | workflow-defined — not played |

---

## Verification

- `workflow status` returns a terminal state (`completed`/`stopped`) after
  a real run finishes or `stop` lands.
- `--dry-run` output names the workflow without contacting the
  coordinator.

## Troubleshooting

- `Failed to start workflow: …` — auth headers missing (`aitbc auth
  login`) or the workflow name is not registered on this coordinator.
- `… requires an admin-role credential … (HTTP 403 — {"detail":"Role
  required"})` — the stored credential is a client JWT; store an admin
  login (`aitbc auth login --credential-name admin`) or pass `--api-key`.
- `Error: No such option '--output'` on `aitbc auth login|logout …` —
  `--output` is a **root-level** flag and must precede the subcommand:
  `aitbc --output json auth login …`, not `aitbc auth login --output json`
  (#3001).
- Replaying the admin login **from hub**: hub has no working SSH path to
  node2, so `ssh node2`/`scp` wallet pulls fail (exit 1 after the connect
  timeout). Stage the provider admin key via the IDE custody fleet copy
  (`credentials/wallets/fleet/<node>/…`), run
  `aitbc auth login --private-key-file <staged>`, then delete the staged
  file — the same path the 26 Nov S66 replay used (#3001).
