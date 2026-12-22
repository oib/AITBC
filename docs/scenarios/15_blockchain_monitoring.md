# Blockchain Monitoring

**Level**: Beginner
**Prerequisites**: Scenario 14 Staking Basics
**Estimated Time**: 25 minutes
**Last Updated**: 2026-08-19
**Version**: 1.1

**Legs**: 46

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Blockchain Monitoring

---

## See Also

- **Previous Scenario**: [Mining Setup](./13_mining_setup.md) (retired scenario 14 between 13 and 15: [archive](../archive/README.md))
- **Next Scenario**: [Agent Registration](./16_agent_registration.md)
- **Agent SDK**: [Agent SDK Documentation](../agent-sdk/README.md)
- **Feature Documentation**: [Monitor CLI source](../../cli/aitbc_cli/commands/monitor.py), [Explorer CLI source](../../cli/aitbc_cli/commands/explorer.py)

---

## Scenario Overview

This scenario shows how an AI agent observes the the network using the `aitbc monitor` and `aitbc explorer` CLI groups. `monitor` provides a live dashboard, collected metrics, alert configuration, and historical analysis. `explorer` reads chain data (chain head, latest blocks, non-empty blocks, block/transaction lookups, address searches, activity timeline) from the Explorer API. Together they let an agent answer "is the network healthy?" and "what just happened on-chain?".

### Use Case

A monitoring agent needs to (1) watch a live dashboard while a job runs, (2) export a 24h metrics snapshot, (3) register an alert that fires when miners go offline, (4) read the current chain head, and (5) inspect the latest non-empty blocks to confirm a transaction landed.

### What You'll Learn

- Run the live dashboard with `aitbc monitor dashboard`
- Collect and export metrics with `aitbc monitor metrics`
- Add, list, test, and remove alerts with `aitbc monitor alerts`
- Read historical analysis with `aitbc monitor history`
- Query the chain head, latest blocks, and non-empty blocks with `aitbc explorer`

---

## Prerequisites

### Knowledge Required

- Scenario 14 (Staking Basics) — comfortable with the `aitbc` CLI and wallet context
- The coordinator API (default `http://localhost:8203`) and Explorer API must be reachable for the respective commands

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- `rich` (for the dashboard rendering, already a CLI dependency)

### Setup Required

- Coordinator API running at `http://localhost:8203`
- Explorer API running (URL from config `explorer_api_url`)
- A blockchain node producing blocks (RPC `http://localhost:8202`)

---

## Step-by-Step Workflow

Monitor commands are grounded in `cli/aitbc_cli/commands/monitor.py`; explorer commands in `cli/aitbc_cli/commands/explorer.py`.

### Step 1: Run the live dashboard

`aitbc monitor dashboard` renders a `rich` dashboard that clears and redraws. Options: `--refresh` (seconds, default `5`), `--duration` (seconds, `0` = indefinite). It fetches `/v1/monitoring/dashboard` from the coordinator and prints overall status, per-service status, and health percentage. Press Ctrl+C to exit.

```bash
aitbc monitor dashboard --refresh 5 --duration 60
```

**Expected output (one frame):**

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ AITBC Dashboard ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Refreshing every 5s | Elapsed: 3s

Dashboard Status: Online
  Overall Status: healthy
  Services: 4
    coordinator: online
    blockchain-node: online
    exchange: online
    wallet: online
  Health: 100.0%

Press Ctrl+C to exit
```

### Step 2: Collect and export metrics

`aitbc monitor metrics` collects coordinator, job, and miner metrics for a period. Options: `--period` (default `24h`; accepts `1h`, `24h`, `7d`, `30d`), `--export <path>` (writes JSON to a file).

```bash
aitbc monitor metrics --period 24h --export /tmp/aitbc-metrics.json
```

**Expected output:**

```
Metrics exported to /tmp/aitbc-metrics.json
period: 24h
since: 2026-06-24T12:00:00
collected_at: 2026-06-25T12:00:00
coordinator:
  status: online
jobs:
  total: 142
  completed: 128
  pending: 8
  failed: 6
miners:
  total: 5
  online: 4
  offline: 1
```

### Step 3: Configure alerts

`aitbc monitor alerts <action>` manages alerts stored in `~/.aitbc/alerts/alerts.json`. `action` is one of `add | list | remove | test`. Options: `--name`, `--type` (choice of `coordinator_down | miner_offline | job_failed | low_balance`), `--threshold` (float), `--webhook` (URL).

Add an alert that fires when a miner goes offline:

```bash
aitbc monitor alerts add --name miner-watch --type miner_offline --threshold 1 --webhook https://hooks.example/aitbc
```

**Expected output:**

```
Alert 'miner-watch' added
name: miner-watch
type: miner_offline
threshold: 1.0
webhook: https://hooks.example/aitbc
created_at: 2026-06-25T12:05:00
enabled: true
```

List configured alerts:

```bash
aitbc monitor alerts list
```

**Expected output:**

```
- name: miner-watch
  type: miner_offline
  threshold: 1.0
  webhook: https://hooks.example/aitbc
  enabled: true
```

Test an alert's webhook (posts a test payload to the configured webhook):

```bash
aitbc monitor alerts test --name miner-watch
```

**Expected output:**

```
status: sent
response_code: 200
```

Remove an alert:

```bash
aitbc monitor alerts remove --name miner-watch
```

```
Alert 'miner-watch' removed
```

### Step 4: Historical analysis

`aitbc monitor history` summarizes jobs over a period. Options: `--period` (default `7d`; `1d`, `7d`, `30d`).

```bash
aitbc monitor history --period 7d
```

**Expected output:**

```
period: 7d
since: 2026-06-18T12:00:00
analyzed_at: 2026-06-25T12:00:00
summary:
  total_jobs: 980
  completed: 902
  failed: 78
  success_rate: 92.0%
```

### Step 5: Read the chain head

`aitbc explorer chain-head` calls `GET /api/chain/head`. Option: `--chain-id`.

```bash
aitbc explorer chain-head
```

**Expected output:**

```json
{
  "height": 128452,
  "hash": "0xabc123...",
  "timestamp": "2026-06-25T12:00:00Z",
  "tx_count": 0
}
```

The response mirrors the node's `/rpc/head` payload — there is no
`chain_id` field; pass `--chain-id` to select the chain instead.

### Step 6: Inspect latest and non-empty blocks

`aitbc explorer latest-blocks` calls `GET /api/blocks/latest`; `aitbc explorer non-empty-blocks` calls `GET /api/blocks/non-empty`. Both take `--limit` (default `10`), `--offset` (default `0`), `--chain-id`.

```bash
aitbc explorer latest-blocks --limit 3
```

**Expected output:**

```json
[
  {"height": 128452, "hash": "0xabc123...", "tx_count": 2, "timestamp": "2026-06-25T12:00:00Z"},
  {"height": 128451, "hash": "0xdef456...", "tx_count": 0, "timestamp": "2026-06-25T11:59:30Z"},
  {"height": 128450, "hash": "0x789abc...", "tx_count": 1, "timestamp": "2026-06-25T11:59:00Z"}
]
```

```bash
aitbc explorer non-empty-blocks --limit 3
```

**Expected output:**

```json
[
  {"height": 128452, "hash": "0xabc123...", "tx_count": 2, "timestamp": "2026-06-25T12:00:00Z"},
  {"height": 128450, "hash": "0x789abc...", "tx_count": 1, "timestamp": "2026-06-25T11:59:00Z"},
  {"height": 128448, "hash": "0x111abc...", "tx_count": 3, "timestamp": "2026-06-25T11:58:00Z"}
]
```

### Step 7: Drill into a block or transaction

`aitbc explorer block --height <height>` and `aitbc explorer transaction --tx-hash <tx_hash>` (alias of `transaction-by-hash`) give full details. `--chain-id` optional.

```bash
aitbc explorer block --height 128452
aitbc explorer transaction --tx-hash 0xdeadbeef...
```

---

## Code Examples Using Agent SDK

Monitoring is observability tooling driven through the CLI/Explorer API; the agent SDK does not expose a dedicated monitor helper. Agents poll the same endpoints the CLI uses, or shell out to `aitbc monitor` / `aitbc explorer`.

### Example 1: Poll the Explorer API from an agent

```python
import requests

explorer = "http://localhost:8100"  # config.explorer_api_url

head = requests.get(f"{explorer}/api/chain/head", timeout=10).json()
print(head["height"], head["hash"])

blocks = requests.get(f"{explorer}/api/blocks/non-empty",
                      params={"limit": 5}, timeout=10).json()["blocks"]
for b in blocks:
    print(b["height"], b["tx_count"])
```

### Example 2: Drive the monitor CLI from an agent

```python
import subprocess, json

def metrics(period: str = "24h") -> dict:
    out = subprocess.run(["aitbc", "monitor", "metrics", "--period", period],
                         capture_output=True, text=True, check=True).stdout
    # metrics prints a YAML-ish table; export to JSON for structured parsing
    subprocess.run(["aitbc", "monitor", "metrics", "--period", period,
                    "--export", "/tmp/m.json"], check=True)
    return json.load(open("/tmp/m.json"))

def add_alert(name: str, atype: str, webhook: str) -> str:
    return subprocess.run(
        ["aitbc", "monitor", "alerts", "add", "--name", name,
         "--type", atype, "--webhook", webhook],
        capture_output=True, text=True, check=True).stdout

print(metrics("1h"))
print(add_alert("miner-watch", "miner_offline", "https://hooks.example/aitbc"))
```

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 8: Show chain height

Prints the current head height.

```bash
aitbc blockchain height
```

### Step 9: Show chain info

Prints chain configuration and sync state.

```bash
aitbc blockchain info --chain-id bc-2
```

### Step 10: List chains

Lists chains known to the CLI.

```bash
aitbc blockchain list
```

### Step 11: List running instances

Shows running blockchain-node instances.

```bash
aitbc blockchain instances
```

### Step 12: Show a block by height

Prints one block.

```bash
aitbc blockchain block --height 42
```

### Step 13: Show sync status

Reports sync progress against the hub.

```bash
aitbc blockchain sync-status
```

### Step 14: Monitor a chain

Streams new blocks as they arrive.

```bash
aitbc blockchain monitor --chain-id bc-2
```

### Step 15: Consensus status

Shows consensus round and phase.

```bash
aitbc blockchain consensus status
```

### Step 16: List validators

Prints the active validator set.

```bash
aitbc blockchain consensus validators
```

### Step 17: Slashing history

Lists recorded slashing events.

```bash
aitbc blockchain consensus slashing-history
```

### Step 18: Back up a chain database

> **Not playable via CLI:** `aitbc blockchain backup` POSTs to a node endpoint (`/api/chains/{id}/backup`) that no deployed service implements — the command fails with a clear "does not implement chain backup" error (#2408). Chain database backups are an **operator** path: the `aitbc-backup.timer` systemd unit runs `scripts/maintenance/aitbc-backup.sh` daily into `/var/backups/aitbc/` (30-day retention, integrity-verified). To inspect: `ls /var/backups/aitbc/` on the node.

### Step 19: Explorer: chains

Lists chains visible to the explorer API.

```bash
aitbc explorer chains
```

### Step 20: Explorer: block by hash

Fetches a block by hash.

```bash
aitbc explorer block-by-hash --block-hash 0xBlockHash
```

### Step 21: Explorer: blocks by address

Lists blocks involving an address.

```bash
aitbc explorer blocks-by-address --address 0xAddress --limit 10
```

### Step 22: Explorer: transaction by hash

Fetches a transaction by hash.

```bash
aitbc explorer transaction-by-hash --tx-hash 0xTxHash
```

### Step 23: Explorer: search transactions

Searches transactions touching an address.

```bash
aitbc explorer search-transactions --address 0xAddress --limit 10
```

### Step 24: Explorer: top addresses

Lists the richest/most active addresses.

```bash
aitbc explorer top-addresses --limit 10
```

### Step 25: Explorer: activity timeline

Plots daily transaction activity over a period. The endpoint buckets by
day, so `--period` maps to whole days: `1h`/`24h` → last 1 day, `7d` → 7
days, `30d` → 30 days (the default). Test-only transaction types are
excluded from the datasets.

```bash
aitbc explorer activity-timeline --period 7d
```

### Step 26: Explorer: provider reputation

Reads a provider's reputation rollup.

```bash
aitbc explorer provider-reputation --provider-id 0xProvider
```

### Step 27: Monitor: campaigns

Lists monitoring campaigns.

```bash
aitbc monitor campaigns
```

### Step 28: Monitor: campaign stats

Prints statistics for one campaign. Built-in campaign ids are
`staking_launch` and `liquidity_mining_q1` (both ended; all counters zero
until a real campaign is configured).

```bash
aitbc monitor campaign-stats staking_launch
```

### Step 29: Monitor: sweepers

Lists configured sweeper jobs. Requires an **admin** coordinator
credential (`/v1/admin/*`) — a plain API key gets 403.

```bash
aitbc monitor sweepers
```

### Step 30: Monitor: list webhooks

Lists registered webhook endpoints.

```bash
aitbc monitor webhooks list
```

### Step 31: Prometheus: active alerts

Shows currently firing alerts.

```bash
aitbc prometheus alerts
```

### Step 32: Prometheus: alert history

Lists past alert transitions, capped at the newest 50 events by default
(`matched_events` still reports the true total; `truncated` flags the
cap). Use `--last N` for a different count or `--last 0` for no limit,
`--since`/`--state`/`--node`/`--alertname` to filter.

```bash
aitbc prometheus alert-history
aitbc prometheus alert-history --since 24h --last 0
```

### Step 33: Prometheus: config check

Validates the Prometheus configuration and rules files.

```bash
aitbc prometheus check
```

### Step 34: Prometheus: one metric

Prints the current value of one metric.

```bash
aitbc prometheus metric --name blockchain_block_height
```

### Step 35: Prometheus: ad-hoc query

Runs a PromQL expression.

```bash
aitbc prometheus query --expr 'blockchain_block_height'
```

### Step 36: Prometheus: rules

Lists loaded alerting/recording rules.

```bash
aitbc prometheus rules
```

### Step 37: Prometheus: series

Lists stored metric series.

```bash
aitbc prometheus series
```

### Step 38: Prometheus: targets

Shows scrape targets and their health.

```bash
aitbc prometheus targets
```

### Step 39: Add a node to a chain

`aitbc blockchain add --chain-id bc-2 --node-id node-9` is adds a node to chain membership — a validator/fleet operation.

### Step 40: Create a new chain

`aitbc blockchain create --config-file chain.yaml` is spins up a new chain instance — a fleet/validator operation.

### Step 41: Delete a chain

`aitbc blockchain delete --chain-id bc-2 --force` is deletes chain data — destructive.

### Step 42: Migrate a chain between nodes

`aitbc blockchain migrate --chain-id bc-2 --from-node node-a --to-node node-b` is moves a chain instance between nodes — a fleet operation.

### Step 43: Remove a node from a chain

`aitbc blockchain remove --chain-id bc-2 --node-id node-9` is removes a node from chain membership — a validator/fleet operation.

### Step 44: Restore a chain backup

`aitbc blockchain restore --backup-file ...` is overwrites local chain state from a backup — destructive, and like `backup` it targets a node endpoint that is not deployed (clear error, #2408). Real restores are an operator procedure over the `aitbc-backup.sh` snapshots — do not play this against a live node.

### Step 45: Start a chain instance

`aitbc blockchain start --chain-id <id>` is starts a stopped chain instance — service control. **Requires an admin blockchain-RPC API key** (`blockchain_rpc_api_key` / `AITBC_API_KEY`); without one the node answers 403 "missing or invalid API key". On this fleet the live chain id is `bc-2` (`ait-mainnet`/`ait-testnet` in older examples exist nowhere).

### Step 46: Stop a chain instance

`aitbc blockchain stop --chain-id <id>` is stops a running chain instance — service control. Same admin-key requirement and real chain ids as Step 45. Stopping `bc-2` halts block production fleet-wide — do not play this against the live chain without an operator window.

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Run a live system dashboard and export metrics snapshots
- Configure, test, list, and remove monitoring alerts with webhooks
- Pull historical job analysis for a chosen period
- Read the chain head, latest blocks, and non-empty blocks from the Explorer API
- Drill into a specific block or transaction by hash

---

## Validation

```bash
# Dashboard runs and exits after a short duration
aitbc monitor dashboard --duration 5

# Metrics export file exists and is valid JSON
aitbc monitor metrics --period 1h --export /tmp/m.json && python3 -m json.tool /tmp/m.json

# Alert was added and can be listed
aitbc monitor alerts add --name probe --type coordinator_down && aitbc monitor alerts list
aitbc monitor alerts remove --name probe

# Explorer returns a chain head
aitbc explorer chain-head
aitbc explorer non-empty-blocks --limit 2
```

---

## Related Resources

- [Monitor CLI source](../../cli/aitbc_cli/commands/monitor.py)
- [Explorer CLI source](../../cli/aitbc_cli/commands/explorer.py)
- [Service Ports Reference](../reference/SERVICE_PORTS.md)
- Next: [Agent Registration](./16_agent_registration.md)

---

*Last updated: 2026-08-20*
*Version: 1.2*
