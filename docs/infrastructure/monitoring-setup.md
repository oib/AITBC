# AITBC Performance Monitoring Setup

## Overview

This document describes the AITBC monitoring stack. It is **agent-first**: metrics are stored as time series in Prometheus, anomalies are exposed as alert rules and structured log events, and any rendering layer is optional. Grafana is not part of the stack because the operational evidence comes from `journalctl`, `curl /health`, `redis-cli` and source-level queries rather than dashboards.

## Monitoring Infrastructure

### Components

1. **Prometheus** - Metrics collection, storage, evaluation and alerting (systemd service).
2. **Node Exporter** - System-level metrics (installed as `prometheus-node-exporter`).
3. **Custom Metrics Exporters** - Application-specific `/metrics` endpoints served by AITBC services.
4. **Alertmanager** (optional) - Routes firing alerts to a webhook, log file, or external system.

### Why no Grafana?

Grafana is a human-facing rendering layer. None of the live incident investigations in this project have used a dashboard; they used the Prometheus query API, service logs and health endpoints. Keeping Grafana running consumes memory and package maintenance cycles for no operational benefit. If a human-on-call rotation is added later, dashboards can be reintroduced, but the metrics substrate does not depend on them.

## CLI integration

The `aitbc prometheus` command lets operators query the local Prometheus instance without writing `curl`:

```bash
aitbc prometheus targets              # scrape target health
aitbc prometheus rules                # loaded recording/alert rules
aitbc prometheus alerts               # current firing/pending alerts
aitbc prometheus alerts --watch       # poll; emit alerts as they start firing and when they resolve (stdout/journal)
aitbc prometheus alerts --watch --alert-log /var/log/aitbc/alerts.log   # and keep them in a file of their own
aitbc prometheus alert-history          # replay that file: events + what is still firing
aitbc prometheus query --expr "blockchain_block_height"
aitbc prometheus check                # promtool config + rules
```

`--prometheus-url` overrides the default `http://127.0.0.1:9090`, or set `prometheus_url` in `.aitbc.yaml`.

In watch mode, each alert state change is emitted as a single JSON line to stdout and also logged: `prometheus_alert_firing` when an alert starts firing (again, if it had resolved), `prometheus_alert_still_firing` when a reminder interval is set (see below), and `prometheus_alert_resolved`, with `duration_seconds`, when it stops. Every record carries `via` (`startup` when the watcher sees a firing alert on its first poll after (re)start, `transition` for a state change, `silence_expired` for an alert that left a silence while still firing, `reminder`), `timestamp` (naive UTC ISO) and `timestamp_unix` (epoch). A poll that Prometheus does not answer changes nothing, so an outage never reads as every alert resolving. With `--alert-log PATH` the same lines are also appended to PATH, rotated at 5 MiB with 5 backups. That file holds only these events plus the `prometheus_watch_started` marker the watcher writes once per (re)start, unlike the service log, which carries one httpx line per poll; if PATH cannot be written the watcher says so once and carries on with the journal and the service log.

A systemd unit is provided in `aitbc-ops:scripts/monitoring/aitbc-prometheus-watch.service`. Install it with:

```bash
sudo cp /opt/aitbc-ops/scripts/monitoring/aitbc-prometheus-watch.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aitbc-prometheus-watch
```

Alert events appear in the journal and, with the installed unit (which passes `--alert-log /var/log/aitbc/alerts.log`), in that file. Follow either with:

```bash
journalctl -u aitbc-prometheus-watch -f
tail -f /var/log/aitbc/alerts.log
```

### Watcher configuration file

The unit loads `/etc/aitbc/prometheus-watch.env` when present. Each key feeds the matching CLI option, so tuning does not require editing the unit:

```bash
# /etc/aitbc/prometheus-watch.env — EnvironmentFile= does not strip inline
# comments; annotate on their own lines.
AITBC_WATCH_INTERVAL=15
AITBC_WATCH_NOTIFY_URL="https://ops.example/hook https://backup.example/hook"
AITBC_WATCH_SILENCE_FILE=/etc/aitbc/silences.json
AITBC_WATCH_REMIND_INTERVAL=14400
AITBC_WATCH_METRICS_FILE=/var/lib/prometheus/node-exporter/aitbc_prometheus_watch.prom
# ntfy mode (SD-2c) — only when pointing at the operator's ntfy server:
# AITBC_WATCH_NOTIFY_FORMAT=ntfy
# AITBC_WATCH_NOTIFY_TOPIC=aitbc-alerts
# AITBC_WATCH_NOTIFY_CLICK=https://hub.example.net/alerts.html
# AITBC_WATCH_NOTIFY_TOKEN=tk_…   (env only — never an argument or part of the URL)
```

`WatchdogSec=75` in the unit restarts the service if the loop hangs; keep it at least 5× `AITBC_WATCH_INTERVAL`.

### Webhook notifications

Each `--notify-url` (repeatable, or space-separated in `AITBC_WATCH_NOTIFY_URL`) receives a `POST` with the full event record as its JSON body — `prometheus_watch_started`, `prometheus_alert_firing`, `prometheus_alert_still_firing` and `prometheus_alert_resolved`, the latter including `duration_seconds`. A URL gets one immediate retry on failure; after that the failure is logged and counted in `aitbc_prometheus_watch_notify_errors_total`, and the watch loop continues — the alert is never lost, it is always in the event log. Keep receiver endpoints free of authentication for private networks, or terminate auth on the receiving side; the URLs are the only secret here, so the env file should be `0600 root:aitbc`.

### ntfy mode (`AITBC_WATCH_NOTIFY_FORMAT=ntfy`)

With `--notify-format ntfy` the watcher posts an ntfy publish body instead — `{topic, title, message, priority, tags, click}` — where only a whitelist ever leaves the host: the alert name, a fleet host name (`hub`, `hub1`, `node0`, `node1`, `node2` — any other label value becomes `fleet`), severity, state text (`started` / `firing` / `still firing` / `resolved`, with duration on resolve) and the `--notify-click` link. No addresses, hashes, keys, paths, env values, labels or annotation text are forwarded. The topic travels inside the body, never in the URL, so `--notify-url` is the server base (`https://ntfy.example.net`) and one URL serves every topic.

The ntfy server is deny-all, so `AITBC_WATCH_NOTIFY_TOKEN` carries the bearer token for `Authorization: Bearer …` — env only, never an argument or part of the URL, and never logged. With the token unset the watcher skips the send, counts it in `aitbc_prometheus_watch_notify_errors_total` and logs one token-free line. Priorities: critical 5, error/high 4, warning 3, info and resolved 2; tags mark the state. The severity floor, still-firing reminders and the silence list behave exactly as in json mode, and the default `json` wire format is unchanged.

The same flags and env keys drive `aitbc-ops:scripts/monitoring/alert-digest.py`, which posts the daily summary as `AITBC daily digest` (priority 2, counts and alert names only), and `aitbc-ops:scripts/monitoring/ntfy-heartbeat.py --kind hourly|daily`, which posts the dead-man heartbeat to the `aitbc-heartbeat` topic (`AITBC_HEARTBEAT_URL`, falling back to the first `AITBC_WATCH_NOTIFY_URL`; same token env). `aitbc-ntfy-heartbeat-hourly`/`daily` `.service`/`.timer` units ship beside them — the hub sends daily at 07:00 UTC and node0 optionally at 07:30 UTC.

That ntfy server is an operator-run side channel hosted outside this repository (SD-2a); this repo only needs the URL, topic and token — never its server setup.

### Silences

`--silence-file` points at a JSON list reloaded every poll, so editing it takes effect within one interval without a restart:

```json
[
  {"match": {"alertname": "ServiceDown", "labels": {"instance": "hub1:9100"}},
   "until": "2026-10-05T00:00:00Z", "reason": "exporter intentionally stopped"},
  {"match": {"labels": {"node": "node2"}},
   "reason": "node2 maintenance — no expiry"}
]
```

`match.alertname` and every entry in `match.labels` must match (subset match); an empty `match` silences nothing. `until` is ISO-8601; omit it for a permanent silence. A silenced transition is still written to the alert log with `"silenced": true` — silence suppresses the webhook push, never the record. An alert whose silence expires or is removed while it still fires emits a fresh `prometheus_alert_firing` with `"via": "silence_expired"` and notifies again. A malformed silence file fails open: it warns once and silences nothing.

For a permanently retired scrape target prefer deleting it at the source — remove the job from that node's own `prometheus.yml` (or stop the remote write that ships its `up` series to the hub) rather than carrying an eternal silence.

### Reading the alert log

`aitbc prometheus alert-history` replays the event log — `--path` (default `/var/log/aitbc/alerts.log`, rotated files pass directly), `--since 24h` or an ISO timestamp, `--alertname`, `--node`, `--state firing|resolved|silenced`, `--last N`:

```bash
aitbc prometheus alert-history --since 24h
aitbc prometheus alert-history --node node0 --state firing
```

The result lists the matching events plus `firing_now`, the alert set still open at end of file — reconstructed from the whole stream, so a resolve outside the `--since` window still clears its alert.

### Still-firing reminders

`--remind-interval SECONDS` re-emits `prometheus_alert_still_firing` (recorded and notified) while an alert stays firing. Silenced alerts are not reminded, and reminders restart their cadence after a Prometheus outage instead of bursting.

### Watcher self-heartbeat

With `--metrics-file` (env `AITBC_WATCH_METRICS_FILE`) the watcher atomically writes a node-exporter textfile every poll:

- `aitbc_prometheus_watch_poll_timestamp_seconds` — last poll attempt (proves the loop is alive even while Prometheus is down)
- `aitbc_prometheus_watch_prometheus_reachable` — 1/0
- `aitbc_prometheus_watch_firing`, `aitbc_prometheus_watch_silenced_firing` — current counts
- `aitbc_prometheus_watch_notify_errors_total` — failed webhook deliveries

The shipped rules include `PrometheusWatchStale` (fires when the heartbeat is absent or older than five minutes). Deployment needs the textfile directory writable by the `aitbc` user — the fleet recipe is `chgrp aitbc /var/lib/prometheus/node-exporter && chmod 2775 ...` (the Debian nodes have no `acl` package for `setfacl`) — and a `ReadWritePaths=/var/lib/prometheus/node-exporter` drop-in for the unit (the deployed unit is a symlink into the checkout, so a drop-in in `aitbc-prometheus-watch.service.d/` carries it rather than uncommenting the repo file). The watcher writes the file world-readable; node-exporter runs as `prometheus` and skips unreadable files with `node_textfile_scrape_error 1`. A node that never ran the watcher has no series and stays invisible to the stale rule; if node-exporter itself dies, `ServiceDown` on the node job is the alert that fires instead.

#### Dead-man coverage (DEADMAN-ALERT-1, #1768)

| failure | alert | severity |
|---|---|---|
| host dies | `ServiceDown` (hub) | critical |
| only the watcher dies | `PrometheusWatchStale` | critical (was warning; a dead watcher means no pushes from that host) |
| a remote-write host's prometheus dies or wedges, host and node-exporter up | `RemoteWriteHostSilent` | critical |
| hub's own prometheus dies | `ServiceDown` on hub1's `hub-prometheus` scrape job | critical |

`RemoteWriteHostSilent` lives in `aitbc_hub_rules.yml` (hub only: on any other host every roster entry would look silent). It compares the static roster recording rule `aitbc_expected_remote_write_host` (keyed on the `node` external label) against each remote host's own prometheus self-scrape `up{job="prometheus"}` — a series only remote_write can deliver, so silence means the remote prometheus or its write path died, not merely a scrape target; `absent()` cannot do this per host. **Edit the roster in that file whenever a host joins or leaves the fleet.** Detection is ~7m (5m staleness lookback + `for: 2m`). The hub self-watch job is a commented sample in `aitbc-ops:scripts/monitoring/prometheus.yml`, to be enabled in hub1's live file only. Deploy order: hub first (`deploy-rules.sh`), then every other host for the `PrometheusWatchStale` severity change; not during a drill.

### Public status page and operator alerts (#3130)

The hub site splits the old alerts page in two. `alerts.html` (nav label "Status") is the **public** view: island availability, block production, validator participation, service tiles, and incidents reduced to severity + public category via `GET /explorer-api/api/status/public` — no alertnames, hostnames, or journal detail. `operator-alerts.html` (`noindex`, linked from the dashboard nav) keeps the internal diagnostics — Prometheus firing cards, watcher event history, service journal — rendered from the explorer endpoints that only make sense on the hub (its Prometheus aggregates the fleet via remote-write, so the firing list is fleet-wide). By operator policy reversal of #3704 (2026-12-02), this page and its backing endpoints are intentionally anonymous like the rest of the hub site except awstats; internal alert and journal detail exposure is accepted policy, not an accidental open boundary:

- `GET /explorer-api/api/alerts` — firing + pending alerts with watcher-heartbeat health; when Prometheus is unreachable the response falls back to replaying the watcher's event log (`"source": "event_log"`) instead of going blank. `silenced` flags come from the log replay since Prometheus does not know watcher silences.
- `GET /explorer-api/api/alerts/history?limit=&alertname=&node=&state=` — the watcher event log, newest first; same filters as `aitbc prometheus alert-history`.
- `GET /explorer-api/api/journal/recent?unit=&priority=&limit=&since_minutes=` — recent journal entries restricted to `aitbc-*` units (priority one of `emerg|alert|crit|err|warning`, limit ≤ 200, since ≤ 7 days). Merges the real-priority and text-level passes described below. Powers the page's Service Journal card; non-aitbc units are rejected and also filtered out after the fetch, so public traffic can never read e.g. sshd or kernel logs.
- `GET /explorer-api/api/journal/counts` — per-node totals from the fleet-wide `aitbc_journal_*` metrics (plus per-unit breakdowns and collector scan age), rendered as the counts strip above the Service Journal entries. The entry list is hub-local; this strip is what makes remote-node journal noise visible on the page — and names the node to SSH into — before `AITBCJournalErrors` fires.

The diagnostics endpoints ride the `/explorer-api/` proxy with the nginx rate limit as the availability boundary; the explorer itself must remain loopback/proxied rather than directly published. The explorer reads `PROMETHEUS_URL` (default `http://127.0.0.1:9090`) and `AITBC_ALERT_LOG` (default `/var/log/aitbc/alerts.log`) from its env files; on other nodes the endpoints answer with whatever local data exists. Journal access comes from `SupplementaryGroups=systemd-journal` in the explorer unit — where an older unit runs, the endpoint returns an empty list with `journal_access: false`.

### Journal error coverage

`aitbc-journal-errors.timer` (every 5 min) runs `aitbc-ops:scripts/monitoring/journal-errors-textfile.py`, which counts warning-and-worse journal entries per unit over a rolling 15-minute window into `/var/lib/prometheus/node-exporter/aitbc_journal.prom`.

Two journald signals are merged, because aitbc services log through stdout: journald tags every such line `PRIORITY=6` (info), so the true level only exists in the message text as a leading `[WARNING]`/`[ERROR]`/`[CRITICAL]` token. Pass 1 fetches `journalctl -p err` (real priorities — systemd's own records like watchdog kills and unit failures), pass 2 fetches `journalctl -g` with a regex for the text levels our services emit; results are deduplicated on the journal cursor. The `/api/journal/recent` endpoint uses the same union, so what the page shows and what the alert counts come from the same definition of "warning-or-worse".

- `aitbc_journal_error_messages{unit}` — real priority ≤ err, or text level ERROR/CRITICAL/FATAL; `AITBCJournalErrors` fires when any is `> 0` for 5 min
- `aitbc_journal_warning_messages{unit}` — real priority warning, or text level WARNING/WARN; page-visible, not alerted
- `aitbc_journal_scan_success` / `aitbc_journal_scan_timestamp_seconds` — collector health; `AITBCJournalScanStale` fires when the timestamp is absent or older than two timer periods (10 min) for 5 min, so a dead collector cannot silently blind `AITBCJournalErrors`

The unit runs as `aitbc` with `SupplementaryGroups=systemd-journal`; install as symlinks into the checkout like the other monitoring units:

```bash
sudo ln -sfn /opt/aitbc-ops/scripts/monitoring/aitbc-journal-errors.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aitbc-journal-errors.timer
```

A single logged error keeps the count non-zero until it slides out of the 15-minute window, so `AITBCJournalErrors` stays up for roughly 15–20 min per burst — long enough to be seen, short enough to clear itself.

### Env-var presence coverage

`aitbc-env-watch.timer` (every 15 min) runs `aitbc-ops:scripts/monitoring/env-watch-textfile.py`, which greps declared env files for `^VAR=` assignment lines and writes `/var/lib/prometheus/node-exporter/aitbc_env_watch.prom`. It exists because a var dropped from an env file is invisible until the service restarts — the running process keeps its old environment (`RECEIPT_SIGNING_KEY_HEX` sat missing from the coordinator env for days in Oct 2026; signing broke only at the eventual restart). The coordinator also self-reports at every boot: production startup logs `Receipt signing: enabled`, or an ERROR the journal collector pages on when the key is unset.

- `aitbc_env_var_present{service,var}` — 1 when the var is assigned in any of the service's env files (OR across files, matching `EnvironmentFile=` stacking); `AITBCReceiptSigningKeyAbsent` fires when it is 0 for 15 min. Entries written `service@unit=VAR:files` only emit this series where the named systemd unit is installed, so hosts that never deploy the service (e.g. hub1, which has no `aitbc-coordinator-api` unit) cannot page the alert (#2233)
- `aitbc_env_watch_scrape_success{file}` / `aitbc_env_watch_timestamp_seconds` — collector health; `AITBCEnvWatchStale` fires on a 45-min-old timestamp
- Only variable names are matched — values are never read, printed, or exported

The watch list is `AITBC_ENV_WATCH` in the unit (`service[@unit]=VAR:file[,file...]` entries; the coordinator receipt key ships as the default, gated on `aitbc-coordinator-api.service` being installed). Install on every monitored host — the `@unit` gate keeps hosts that never deploy a watched service quiet:

```bash
sudo ln -sfn /opt/aitbc-ops/scripts/monitoring/aitbc-env-watch.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aitbc-env-watch.timer
```

## Prometheus-first metrics

### Core AITBC metrics

The blockchain node main process exposes `/metrics` on `AITBC_NODE_METRICS_PORT` (default `9009`). The RPC process and the coordinator API also expose `/metrics` (or `/prometheus`) on their normal ports. Key series to watch:

**Note on RPC metrics.** The RPC process imports Python modules that define node-only gauges such as `blockchain_block_height`, `blockchain_poa_valid_subscribers` and `blockchain_sync_lag_blocks`, but it does not update them. Those series are zero or stale on the RPC target, so `aitbc-ops:scripts/monitoring/prometheus.yml` drops them with `metric_relabel_configs` on the `node2-blockchain-rpc` job. The canonical values are scraped from the node target on port `9009`.

- `blockchain_block_height` - current block height.
- `blockchain_poa_valid_subscribers{chain_id}` - number of valid subscribers at block broadcast time.
- `blockchain_poa_broadcast_skipped_total{chain_id}` - blocks skipped because no subscribers were present.
- `blockchain_block_processing_duration_seconds` - block processing latency histogram.
- `blockchain_sync_import_phase_seconds{phase}` - per-phase block import timing (#1276); `SyncImportPhaseSlow` alerts on `tx_apply`/`commit` p99.
- `blockchain_transactions_total{status}` - transaction outcomes.
- `blockchain_rpc_request_duration_seconds` / `blockchain_rpc_requests_total{method,status}` - RPC latency and errors.
- `gossip_subscribers_total`, `gossip_subscribers_topic_*`, `gossip_broadcast_subscribers_total` - in-memory and broadcast subscriber counts.
- `gossip_publications_rate_per_sec`, `gossip_queue_size_by_topic` - gossip throughput and back-pressure.

### Application-specific metrics

Coordinate with each service's metrics endpoint:

- `coordinator_jobs_submitted_total`, `coordinator_jobs_completed_total`, `coordinator_jobs_failed_total`
- `jobs_in_queue`, `miner_active_jobs`, `miner_error_rate`
- `poolhub_miners_online`

## Alert rules

Store rules in `/etc/prometheus/aitbc_rules.yml` and load them from `prometheus.yml`.

```yaml
groups:
  - name: aitbc
    rules:
      - alert: BlockProposedButNoSubscribers
        expr: |
          (
            blockchain_poa_valid_subscribers{chain_id!~".*island.*"} == 0
            and on() (increase(blockchain_poa_broadcast_skipped_total{chain_id!~".*island.*"}[1m]) > 0)
          )
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: "Block {{ $labels.chain_id }} produced but has zero valid subscribers"
          description: "Proposer is producing blocks on {{ $labels.chain_id }} but no follower is subscribed; blocks are not being broadcast."

      - alert: BroadcastSkipped
        expr: increase(blockchain_poa_broadcast_skipped_total{chain_id!~".*island.*"}[5m]) > 0
        for: 1m
        labels:
          severity: warning
        annotations:
          summary: "Blocks are being skipped on {{ $labels.chain_id }} due to no subscribers"

      - alert: ServiceDown
        expr: up == 0
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: "Service {{ $labels.instance }} is down"

      - alert: BlockProcessingTooSlow
        expr: histogram_quantile(0.95, rate(blockchain_block_processing_duration_seconds_bucket[5m])) > 1
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Block processing p95 exceeds 1 second"

      - alert: RpcErrorsSpiking
        expr: |
          (
            rate(rpc_client_errors_total[5m])
            + rate(rpc_server_errors_total[5m])
          ) / clamp_min(rate(rpc_requests_total[5m]), 1) > 0.05
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "RPC error rate is spiking"
```

### Chain head stall

`ChainHeadStalled` (critical, in `aitbc_rules.yml`, tests in `aitbc_rules_test.yml`) fires when `aitbc_messaging_chain_head_height` — the RPC process's scrape-time read of the highest block in the local chain DB — has not advanced for 15 minutes, held for 2 more. It covers the case the other rules miss: every node up but stuck at the same height, where `ServiceDown` and `SyncLagHigh` stay quiet. Heartbeat blocks seal about every 68 s and a stand-in proposer takes over within about 2 minutes, so 15 minutes is a stall rather than a slow round.

- Firing on every host: the chain stopped producing — check proposer rotation and attestation arrival (`AttestationValidatorSilent`).
- Firing on one host: that node stopped importing — check its sync peer and gossip connection.
- A failing scrape-time collect freezes the gauge too; the rpc journal then logs `messaging metrics: collect failed`.

It stays quiet until Prometheus holds 15 minutes of history, and never fires on a fresh node whose chain DB is still empty.

`ChainHeadMetricMissing` (warning) is the blind-spot guard: it fires when a target answers scrapes but exposes no `aitbc_messaging_chain_head_height`, so `ChainHeadStalled` cannot see a stall there. The gauge is served by the RPC process, so the `up` side is matched on the `blockchain-rpc` job family (`(.*-)?blockchain-rpc` covers `aitbc3-blockchain-rpc`), and the join is `on(instance, node)` — followers remote-write identical instance strings (all scrape `localhost`/`127.0.0.1:8202`), so the `node` external_label is what keeps one host's gauge from suppressing another host's gap. Hub's own local series carry no `node` label and match the empty value.

### Authority account balances

The node exporters carry no account balances, so nothing warned when the escrow settlement authority ran short of fee float. Escrow release and refund debit `max(36, amount // 100)` units (1% of the settled amount) from that account; once its balance is below the fee, both fail and the escrowed funds stay locked until it is topped up. `aitbc-ops:scripts/monitoring/authority-balances-textfile.py` reads the settlement and bridge release authorities from the local RPC and writes them as a node_exporter textfile, once a minute, from `aitbc-authority-balances.timer`:

| Series | Meaning |
|---|---|
| `aitbc_authority_balance_units{role,address}` | balance in units (1 AIT = 36,000,000); left out when the read failed, so a stale value never reads as current |
| `aitbc_authority_nonce{role,address}` | account nonce |
| `aitbc_authority_scrape_success{role,address}` | 1 when the account was read in the last run, else 0 |
| `aitbc_authority_scrape_timestamp_seconds` | Unix time the last run finished |

Alerts in `aitbc-ops:scripts/monitoring/aitbc_hub_rules.yml` (tests in `aitbc_rules_test.yml`). The authority rules live in their own file because they are only valid where the exporter runs: `AuthorityBalanceStale` uses `absent()`, so loading them on a host without the timer fires the alert permanently. Every host loads `aitbc_rules.yml`; only hub also loads `aitbc_hub_rules.yml`.

| Alert | Fires when | Severity |
|---|---|---|
| `AuthorityFloatLow` | settlement authority below 9,000,000 units (0.25 AIT, about 25 AIT of settled volume) for 2 minutes — a capability guard: the account signs marketplace `ESCROW_RELEASE`/`REFUND` only when `/rpc/escrow/settle` is invoked and has had zero sends since the 7 Oct 2026 rotation (SD-5) | warning |
| `AuthorityFloatCritical` | settlement authority below 1,800,000 units (0.05 AIT, about 5 AIT of settled volume) for 2 minutes | critical |
| `SellEscrowFloatLow` | sell-escrow account below 3,600,000 units (ten settle/refund TRANSFER fees) for 2 minutes — needs an `AITBC_WATCH_ACCOUNTS` `sell_escrow:` extra | warning |
| `SellEscrowFloatCritical` | sell-escrow account below 720,000 units (two fees) for 2 minutes | critical |
| `BridgeAuthorityAccountMoved` | the bridge release authority's balance fell or its nonce changed within 15 minutes | critical |
| `AuthorityBalanceUnreadable` | an account could not be read for 5 minutes | warning |
| `AuthorityBalanceStale` | the textfile is missing or older than 5 minutes, for 5 minutes | warning |

The bridge release authority has no low-balance alert on purpose. `BRIDGE_RELEASE` and `BRIDGE_REFUND` carry a pseudo-sender (no account, no nonce, no debit) and the authority only signs them, so its balance cannot run out; a balance that falls or a nonce that moves means its key sent a transaction.

Install on the node that runs Prometheus (hub): copy the `.service` and `.timer` to `/etc/systemd/system/`. Watched roles resolve from the live chain parameters at run time (`escrow_settlement_authority`, `bridge_release_authority`, `bond_slash_authority`, `governance_executors`) and follow rotations automatically; `AITBC_WATCH_ACCOUNTS` holds only fallbacks for those roles plus always-on extras — the `sell_escrow` watch needs a `sell_escrow:<address>` entry there (the `AIT_SELL_ESCROW` account; re-point it when the key rotates). Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now aitbc-authority-balances.timer
sudo promtool check rules /etc/prometheus/aitbc_rules.yml /etc/prometheus/aitbc_hub_rules.yml   # after copying both rules files
sudo systemctl reload prometheus
curl -s localhost:9100/metrics | grep '^aitbc_authority_'
```

Hub's `rule_files:` in `/etc/prometheus/prometheus.yml` lists `aitbc_hub_rules.yml` after `aitbc_rules.yml`; non-hub hosts list `aitbc_rules.yml` only. Roll back with `systemctl disable --now aitbc-authority-balances.timer`, removing `/var/lib/prometheus/node-exporter/aitbc_authority.prom`, and restoring the previous rules file. Nothing here touches a validator, a node process or the chain.

## Bridge validator-set health

`aitbc-ops:scripts/monitoring/bridge-set-textfile.py` reads `chain.db` read-only (`mode=ro`) and exports the bridge validator-set gauges — active rows, how many are also current consensus attesters (`possible_signers`), the multisig threshold, set age, a freshness flag, and scrape success. `aitbc-bridge-set.timer` runs it minutely on the hub:

| Alert | meaning | severity |
|---|---|---|
| `BridgeSetCannotMeetThreshold` | `possible_signers` below the multisig threshold — releases cannot collect enough signatures | warning |
| `BridgeSetStale` | the freshness flag is 0 | warning |

Two details that bit in practice:

- The unit needs exactly one variable from the node's configuration — `VALIDATOR_SET` — so `possible_signers` follows consensus rotations. It must come from a **dedicated env file**: `/etc/aitbc/bridge-set.env`, root-owned mode `0600`, holding exactly one `VALIDATOR_SET=` line. Never point the unit at `/etc/aitbc/blockchain-node.env` — that file also carries `PROPOSER_KEY`, `VALIDATOR_KEYS` and `BRIDGE_RELEASE_PRIVATE_KEY`, and `EnvironmentFile=` loads every line into the unit's process environment. `AITBC_CHAIN_DB` and `AITBC_TEXTFILE_DIR` are `Environment=` lines in the unit itself.
- The `.prom` file is written mode `0644` before the atomic rename — `node_exporter` scrapes as the `prometheus` user, so a `0600` file would exist on disk while Prometheus saw no series (and `absent()`-style alerts silently evaluated nothing).

Create the env file without printing the set — extract the existing line straight into place:

```bash
sudo install -m 600 -o root -g root /dev/null /etc/aitbc/bridge-set.env
sudo sh -c "grep '^VALIDATOR_SET=' /etc/aitbc/blockchain-node.env >> /etc/aitbc/bridge-set.env"
```

If a drop-in is used to point an older unit at the env file, remember that `EnvironmentFile=` entries in a drop-in are **appended**, not replaced — reset the base list first or the unit keeps sourcing the old file too:

```ini
[Service]
EnvironmentFile=
EnvironmentFile=/etc/aitbc/bridge-set.env
```

`set_fresh` mirrors `_check_validator_set_freshness` in `bridge_validator.py`: the **latest registered epoch never decays** — only a *superseded* epoch burns the grace window (`AITBC_BRIDGE_SET_GRACE_SECONDS`, default 7200). The gauge does not fall just because time has passed since registration.

Install is the same manual shape as the authority exporter — copy `aitbc-bridge-set.service` and `.timer` to `/etc/systemd/system/` on the node that runs the exporter (hub), `daemon-reload`, `enable --now aitbc-bridge-set.timer`, `promtool check rules` after copying `aitbc_hub_rules.yml`, then `systemctl reload prometheus`. Only the hub needs it; the rules live in `aitbc_hub_rules.yml`.

## Attestation arrival

`aitbc-ops:scripts/monitoring/attestation-arrival-textfile.py` reads `data/*/chain.db` read-only (`mode=ro`) and measures the sealed outcome of remote attestation: each block's `block_metadata.attestations` lists only the remote signatures that arrived before sealing, so a validator absent from the list was too late or never arrived. `aitbc-attestation-arrival.timer` runs it minutely on **every** host — the sealed chain is byte-identical fleet-wide and every node's local Prometheus loads `aitbc_rules.yml`, so the series must exist locally for the rules to fire there (hub sees all five via remote_write either way). This is the M6 detector: a validator that stops attesting while still proposing shows up as a rising `aitbc_attestation_consecutive_missed{validator=...}` streak while quorum and proposer rotation stay green.

Alerts in `aitbc-ops:scripts/monitoring/aitbc_rules.yml` (group `aitbc-attestation-arrival`):

| alert | meaning | severity |
|---|---|---|
| `AttestationValidatorSilent` | a validator missed every owed remote attestation for ≥20 consecutive blocks back from the head, for 10 min | warning |
| `AttestationArrivalDegraded` | `arrival_share` under 0.97 across the 200-block window, for 30 min (one 4-of-4 validator missing ~10% lands ~0.967) | warning |
| `AttestationArrivalCheckStale` | the exporter's timestamp is older than an hour, for 10 min | warning |
| `AttestationArrivalCheckFailed` | `scrape_success` is 0 — the chain.db could not be opened, for 10 min | warning |

None of the four uses `absent()`, so a host without the timer stays quiet rather than firing. Install is the fleet-wide manual shape — link the pair on every host, `daemon-reload`, `enable --now`:

```bash
sudo ln -sfn /opt/aitbc-ops/scripts/monitoring/aitbc-attestation-arrival.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aitbc-attestation-arrival.timer
```

The service runs `ProtectSystem=strict` with `ReadOnlyPaths=/var/lib/aitbc` — verified to read a WAL-mode chain.db under that sandbox (the running node keeps the `-shm`/`-wal` pair present, which the read-only open needs). On a fresh chain nothing fires: streaks cannot reach 20 below ~h20 and `arrival_share` is 1.0 while everyone attests.

## Island swarm probe (#1271)

`IncusProxyProbeFailed`/`IncusProxyProbeSilent` watch the island IPFS perimeter — fresh dials to each member's public `:4002` must complete a real peering, or new swarm members are silently blackholed while existing peerings keep working. The island swarm is a libp2p **private network**: pnet auth precedes multistream, so unauthenticated TCP probes (the original blackbox_exporter `tcp_ipfs_libp2p` design) are accept-then-FIN rejected by design and could never measure these endpoints.

The working probe is `aitbc-island-swarm-probe.timer` on **each island member**: every minute it runs `ipfs swarm connect` to every *other* member's public multiaddr (self-dial fails with "dial to self attempted", so the peer list excludes the local node) and writes `aitbc_island_swarm_probe_success{peer,instance}` + duration to the node_exporter textfile. Series reach hub over the member's `remote_write`. Per-host peers live in `/etc/aitbc/aitbc-island-swarm-probe.env` as `AITBC_ISLAND_SWARM_PROBE_PEERS="name=<multiaddr> ..."`; the script default covers the two-member bc-2 island.

```bash
sudo ln -sfn /opt/aitbc-ops/scripts/monitoring/aitbc-island-swarm-probe.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aitbc-island-swarm-probe.timer
```

Install only on hosts running `aitbc-island-ipfs.service` with a live repo — the probe needs the swarm key. A member without the timer simply contributes no series; `IncusProxyProbeSilent` fires only when *every* probing host is silent for 15m.

## Scrape configuration

Prometheus scrapes only local targets — the shipped `/etc/prometheus/prometheus.yml` sample lists `localhost` jobs only. Remote series still reach the hub: every node's Prometheus pushes to hub over `remote_write` (hub runs `--web.enable-remote-write-receiver`), which is how the public alerts page shows a fleet-wide firing list and how the hub-side rules see follower series. The scrape list itself stays local:

**Alert-state series are not remote-written.** Every follower also evaluates `aitbc_rules.yml` locally, but hub evaluates the same rules over the remote-written raw series — so a follower's own `ALERTS`/`ALERTS_FOR_STATE` output would land on hub with the same labelset and a different `active-since` value, and the receiver rejects it (duplicate-sample 400, which drops the whole batch). Each follower's `write_relabel_configs` therefore drops alert-state series before pushing. node0 is the exception in shape only: it runs host-local alerts (`/etc/prometheus/alerts.yml`) that hub cannot evaluate, so instead of dropping all alert-state it drops only series lacking the marker label `origin="node0-local"` — the relabel joins `__name__;origin` and a missing label produces the trailing-empty match. Shared-rule alert names need no list maintenance; only the marker convention matters.

```yaml
global:
  scrape_interval: 15s
  evaluation_interval: 15s

alerting:
  alertmanagers:
    - static_configs:
        - targets: ['localhost:9093']

rule_files:
  - aitbc_rules.yml

scrape_configs:
  - job_name: 'prometheus'
    static_configs:
      - targets: ['localhost:9090']

  - job_name: 'node-exporter-local'
    static_configs:
      - targets: ['localhost:9100']

  # Blockchain node main process metrics (chain height, subscribers, broadcast skipped)
  - job_name: 'node2-blockchain-node'
    static_configs:
      - targets: ['localhost:9009']
        labels:
          node: <node2>
          service: blockchain-node

  - job_name: 'node2-blockchain-rpc'
    static_configs:
      - targets: ['localhost:8202']
        labels:
          node: <node2>
          service: blockchain-rpc

  # Coordinator API and market only run on the hub node by default.
  # - job_name: 'node2-coordinator-api'
  #   static_configs:
  #     - targets: ['localhost:8203']  # check-ports: ignore
  #       labels:
  #         node: <node2>
  #         service: coordinator-api
  #   metrics_path: '/prometheus'
  #   scrape_interval: 15s
  #
  # - job_name: 'node2-market'
  #   static_configs:
  #     - targets: ['localhost:8104']
  #       labels:
  #         node: <node2>
  #         service: market
  #   metrics_path: '/metrics'
  #   scrape_interval: 15s
```

## Making Prometheus more useful on `<node2>`

Since `<node2>` has more hardware than `hub`:

1. **Run Prometheus on the local node.** Deployed fleet-wide; each node scrapes only `localhost` targets. The central view is hub: every node's Prometheus remote-writes to hub's `--web.enable-remote-write-receiver`, so hub's `aitbc_hub_rules.yml` and the public alerts page see fleet series.
2. **Add recording rules** for expensive queries used in alerts and ad-hoc investigation:
   ```yaml
   - record: aitbc:block_interval_seconds:rate5m
     expr: 60 / rate(blockchain_block_height[5m])
   ```
3. **Expose process and chain metrics.** The blockchain node main process now serves `/metrics` on port `9009` via `AITBC_NODE_METRICS_PORT` and exports chain height, valid subscriber counts and broadcast-skip counters.
4. **Promote operational log lines.** `BROADCAST SKIPPED` and similar events are now logged at `WARNING` and counted in `blockchain_poa_broadcast_skipped_total` so an agent sees both the event and the metric.
5. **`prometheus-node-exporter` runs on every node** (deployed). System metrics are cheap and make it easy to distinguish code bugs from resource exhaustion; its textfile directory is also how the alert watcher, journal-errors and authority-balance collectors publish their series.
6. **Use the fleet retention standard.** `<node2>` runs the same Prometheus retention as every other node (see *Maintenance → Retention standard*); there is no per-node override. Size the disk from `node_filesystem_avail_bytes`.
7. **Use the Prometheus expression API for checks.** Example:
   ```bash
   curl -s 'http://localhost:9090/api/v1/query?query=blockchain_poa_valid_subscribers'
   ```

## Installation

### Debian stable

```bash
sudo apt update
sudo apt install prometheus prometheus-node-exporter
```

If you want Alertmanager:

```bash
sudo apt install prometheus-alertmanager
```

### Systemd

```bash
sudo systemctl enable --now prometheus
sudo systemctl enable --now prometheus-node-exporter
```

### Reload after config changes

```bash
sudo promtool check config /etc/prometheus/prometheus.yml
sudo promtool check rules /etc/prometheus/aitbc_rules.yml
sudo systemctl reload prometheus
# or, if the service does not pick up the new config:
sudo systemctl restart prometheus
```

## Testing

### Verify a metrics endpoint

```bash
curl -s http://localhost:8202/metrics | grep blockchain_poa_valid_subscribers
curl -s http://localhost:8203/prometheus | head
```

### Verify Prometheus targets

```bash
curl -s http://localhost:9090/api/v1/targets
curl -s http://localhost:9090/api/v1/rules
```

## Maintenance

### Regular tasks

1. Review firing and pending alerts.
2. Check retention and disk usage.
3. Verify all scrape targets are healthy.
4. Add recording rules for any query that becomes slow.

### Retention standard

Every node runs Prometheus with the package default retention: no `--storage.tsdb.retention.*` flags, which Prometheus 2.53 resolves to 15 days and no size limit. Do not set per-node retention overrides; to change retention, change it on every node.

The flags live in `/etc/default/prometheus` (`ARGS=`, read by `prometheus.service`) and only role flags belong there. Every node pins the UI/API to loopback — nothing scrapes `:9090` cross-host (fleet scrape targets are all `127.0.0.1`, and remote-write is push-based), so `0.0.0.0` only exposes an unauthenticated metrics/query surface. `hub` additionally receives remote writes.

```
# every node except hub
ARGS="--web.listen-address=127.0.0.1:9090"
# hub
ARGS="--web.enable-remote-write-receiver --web.listen-address=127.0.0.1:9090"
```

Check the effective value on a node (it should print `15d`):

```bash
curl -s http://localhost:9090/api/v1/status/runtimeinfo | python3 -c 'import sys,json; print(json.load(sys.stdin)["data"]["storageRetention"])'
```

For scale, on 2026-10-01 the TSDB held between 0.06 and 1.0 GiB per node for 15 days of data.

### Backup

```bash
# Prometheus data
sudo tar -czf /tmp/prometheus-backup.tar.gz /var/lib/prometheus
```

### Troubleshooting

| Symptom | Check |
|---------|-------|
| Metrics not appearing | `systemctl status prometheus`; `curl` the service `/metrics` endpoint. |
| High memory usage | Reduce scrape interval or retention; check for high-cardinality labels. |
| Alerts not firing | `promtool check rules` and `curl http://localhost:9090/api/v1/alerts`. |
| No subscribers alert | Verify gossip/Redis lease state; check `blockchain_poa_valid_subscribers`. |
