# Coordinator Workflows

**Level**: Intermediate
**Prerequisites**: Scenario 10 Agent SDK Identity, Scenario 34 Hub↔Customer Node End-to-End
**Estimated Time**: 15 minutes
**Last Updated**: 2026-12-19
**Version**: 1.2

**Legs**: 5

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
>
> **Execution gate (#4918):** a real `workflow run` is refused with
> `HTTP 501 "Orchestration simulation is disabled; workflow execution is
> not production-ready"` unless the coordinator sets
> `ENABLE_ORCHESTRATION_SIMULATION=true` — a non-production development
> flag whose step executors return simulated results. Production and
> sandbox coordinators leave it unset, so step 4 below documents the
> refusal as the expected outcome; `status`/`stop` apply only to
> executions created while the flag is on.

This scenario covers the `aitbc workflow` group: registering a workflow
definition, listing the registry, dry-running and attempting a real run
(the execution gate), and — on coordinators where execution is enabled —
polling status and stopping a run.

### Use Case

An operator registers a small workflow definition, previews it with
`--dry-run`, then observes the coordinator's real-execution gate — a
documented `HTTP 501` refusal on production and sandbox coordinators —
before the execution lifecycle (`status`/`stop`) which applies only when
an operator enables `ENABLE_ORCHESTRATION_SIMULATION` on a
non-production coordinator.

### What You'll Learn

- `workflow create` — register a workflow definition (`--steps-file` JSON)
- `workflow list` — workflows registered on the coordinator
- `workflow run` — `--dry-run` preview, then the real-execution gate (501)
- `workflow status` / `workflow stop` — execution lifecycle, when enabled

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
- This scenario creates its own workflow in step 1 — no pre-registered
  name needed.
- After login, **`aitbc auth status`** must show `admin@default` with **`role=admin`**. If the slot shows `role=client`, workflow `list`/`run` return HTTP 403 even though the credential name is `admin` — re-login with a coordinator-admin wallet or API key (see troubleshooting).

---

## Steps

### 0. Verify admin credential (hub)

```bash
aitbc auth status
```

Confirm `admin@default` lists **`role=admin`** before continuing.

### 1. Create a workflow

`workflow create` registers a definition; `--steps-file` takes a JSON
**object** mapping step names to step specs (not a list):

```bash
cat > /tmp/s66-steps.json <<'EOF'
{
  "step_1": {"name": "noop", "step_type": "inference", "action": "noop"}
}
EOF
aitbc workflow create --name s66-demo --description 'S66 workflow gate check' \
  --steps-file /tmp/s66-steps.json
```

**Expected output:** `Workflow 's66-demo' registered as <id>` plus the
new workflow's `ID:` and a `Run it with:` hint (HTTP 200). Re-running
with the same name creates a second workflow — names are not unique; use
`workflow list` to tell them apart.

### 2. List workflows

```bash
aitbc workflow list
aitbc workflow list --format json
```

**Expected output:** the coordinator's registered workflow names and
states — `s66-demo` from step 1 appears alongside any pre-existing
entries.

### 3. Dry-run

```bash
aitbc workflow run --workflow-name s66-demo --dry-run
```

Prints what would execute — resolves the workflow name against the
coordinator's registry, then echoes the `POST …/execute` request and
payload without sending it. No execution, no spend.

### 4. Real run — the execution gate

```bash
cat > /tmp/workflow.yaml <<'EOF'
region: eu
max_price: 100
EOF
aitbc workflow run --workflow-name s66-demo --config /tmp/workflow.yaml
```

**Expected output (default coordinator):** a non-zero exit with
`Failed to start workflow: {"detail":"Orchestration simulation is
disabled; workflow execution is not production-ready"}` — the server's
`HTTP 501` execution gate. This is the documented contract, not a
playbook failure: real execution is deliberately disabled until the
orchestration pipeline is production-ready.

On a **non-production** coordinator where an operator has set
`ENABLE_ORCHESTRATION_SIMULATION=true`, the same command instead returns
`Execution ID: exec_…` and `Status: …` — continue to step 5 with that id.
The flag's step executors return simulated results; treat the run as a
lifecycle exercise, not real work.

### 5. Status and stop (only when execution is enabled)

`workflow status` takes **only** an execution id — the `exec_…` value
printed by a real `run` in step 4 (no `--workflow-name`):

```bash
aitbc workflow status --execution-id <execution_id>
```

`aitbc workflow stop` needs **both** the workflow name and the execution
id — a write; not played on a workflow the operator did not start:

```bash
aitbc workflow stop --workflow-name s66-demo --execution-id <execution_id>
```

---

## Cost Table

| Step | Spend |
|---|---|
| `create`, `list`, `status`, `run --dry-run` | 0 AIT |
| `run` (real) | refused at the gate (HTTP 501) — 0 AIT; only spends when an operator enables simulation |
| `stop` | write — only when an execution exists |

---

## Verification

- `workflow list` shows the `s66-demo` workflow created in step 1.
- `--dry-run` output names the workflow and echoes the `POST …/execute`
  request without sending it.
- A real `run` returns the documented `HTTP 501` execution-gate refusal
  (or an `execution_id` on a coordinator with simulation enabled);
  `status`/`stop` apply only to that execution id.

## Troubleshooting

- `Failed to start workflow: {"detail":"Orchestration simulation is
  disabled; workflow execution is not production-ready"}` — **expected**:
  the execution gate (HTTP 501). Real `run` needs an operator-enabled
  `ENABLE_ORCHESTRATION_SIMULATION=true` on a non-production coordinator.
- `Failed to start workflow: …` (other detail) — auth headers missing
  (`aitbc auth login`) or the workflow name is not registered on this
  coordinator.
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
