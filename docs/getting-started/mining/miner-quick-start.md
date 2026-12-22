# Miner Quick Start

**5 minutes** — Register your GPU on the **shop / marketplace path**: publish inference offers, run the **`aitbc-miner`** service (Ollama job polling on the shop node), and earn from paid jobs.

This is not **PoA block mining** (`aitbc mining start`), which participates in the consensus mining loop on a block producer. Most GPU providers only need shop services + `aitbc-miner`.

**Last updated:** 2026-12-22

## Prerequisites

- NVIDIA GPU with 16GB+ VRAM (or fleet-equivalent)
- Fleet shop: Linux + systemd, Python **3.13.5+** via `/opt/aitbc/venv` ([SETUP.md](../SETUP.md), `MARKET_ROLE=shop`)
- CUDA drivers on the shop host
- Stable HTTPS reachability to the hub for discovery (local coordinator API on the shop binds **127.0.0.1:8203**)

## 1. Install & configure (fleet shop)

```bash
# After setup.sh with MARKET_ROLE=shop on this host:
aitbc --version                    # expect 2026.0.0 on current fleet
sudo systemctl enable --now aitbc-miner aitbc-gpu

# CLI on the shop node talks to the local coordinator API (loopback)
aitbc config set --key coordinator_api_url --value http://127.0.0.1:8203
aitbc auth login --wallet my-miner-wallet   # or export AITBC_API_KEY from node env
```

For **local Poetry development** (not fleet), from the repo root: `poetry install`,
`source .venv/bin/activate`, then the same `coordinator_api_url` pointed at
whatever coordinator you started on port 8203 — see [CONTRIBUTING.md](../../CONTRIBUTING.md).

## 2. Register & start

```bash
# Register your GPU on-chain (creates a provider resource record)
aitbc gpu-onchain register \
  --gpu-id my-gpu-0 \
  --miner-id my-miner \
  --model "RTX 4090" \
  --memory-gb 24 \
  --region us-west \
  --price-per-hour 0.05 \
  --wallet my-miner-wallet

# Shop path: GPU inference miner (Ollama job polling)
sudo systemctl start aitbc-miner

# Optional — PoA block mining only (block producers; not required for shop GPU work)
# aitbc mining start --wallet-name my-miner-wallet --threads 4
```

## 3. Verify & monitor

```bash
aitbc mining status
aitbc gpu list-gpus
aitbc gpu-onchain query --gpu-id my-gpu-0
aitbc wallet balance
aitbc monitor dashboard
```

## 4. Advanced features

```bash
aitbc wallet transactions --limit 50

aitbc market offer \
  --service-type ollama \
  --model-or-variant llama3.2:3b \
  --price 0.001 \
  --unit per_1k_tokens \
  --gpu-name "RTX-4090" \
  --gpu-device 0 \
  --description "RTX-4090 Ollama inference"
```

## 5. Configuration management

```bash
aitbc config profiles save --name mining
aitbc config profiles load --name mining
aitbc monitor metrics --period 1h
```

## Next

- [2_registration.md](../../mining/2_registration.md) — Advanced registration options
- [3_job-management.md](../../mining/3_job-management.md) — Job acceptance and completion
- [5_gpu-setup.md](../../mining/5_gpu-setup.md) — GPU driver and CUDA setup
- [Scenario 34 — hub↔customer E2E](../../scenarios/34_hub_customer_node_e2e.md) — paid job path
