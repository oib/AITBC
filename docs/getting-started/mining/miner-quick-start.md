# Miner Quick Start

**5 minutes** — Register your GPU on the **shop / marketplace path**: publish inference offers, run the **`aitbc-miner`** service (Ollama job polling), and earn from paid jobs.

This is not the same as **PoA block mining** (`aitbc mining start`), which participates in the consensus mining loop on a node that produces blocks. Most GPU providers only need shop services + `aitbc-miner`; skip `aitbc mining start` unless you operate a block producer.

## Prerequisites

- NVIDIA GPU with 16GB+ VRAM (V100, A100, RTX 3090+)
- Python 3.13+, CUDA drivers installed
- 50GB+ storage, stable internet

## 1. Install & Configure

```bash
pip install -e .                                        # from monorepo root
aitbc config set --key coordinator_url --value http://localhost:8203
export AITBC_API_KEY=your-key

# Verify installation
aitbc --version
aitbc --debug
```

## 2. Register & Start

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

# Optional — PoA block mining only (block producers / pool participants; not required for shop GPU work)
# aitbc mining start --wallet-name my-miner-wallet --threads 4

# Shop path: GPU inference miner (Ollama job polling) — this is what earns from marketplace jobs
sudo systemctl start aitbc-miner
```

## 3. Verify & Monitor

```bash
# Shop GPU / wallet status (PoA mining status only if you started `aitbc mining start`)
aitbc mining status
aitbc gpu list-gpus                                      # local GPU inventory
aitbc gpu-onchain query --gpu-id my-gpu-0                # on-chain record
aitbc wallet balance                                     # check token balance
aitbc monitor dashboard                                  # real-time monitoring
```

## 4. Advanced Features

```bash
# Track earnings through your wallet transaction history
aitbc wallet transactions --limit 50

# Market integration — publish a GPU-backed inference offer
# (verifies the model exists on the local Ollama at :11434 first)
aitbc market offer \
  --service-type ollama \
  --model-or-variant llama3.2:3b \
  --price 0.001 \
  --unit per_1k_tokens \
  --gpu-name "RTX-4090" \
  --gpu-device 0 \
  --description "RTX-4090 Ollama inference"
```

## 5. Configuration Management

```bash
# Configuration profiles (save the current config under a name, reload later)
aitbc config profiles save --name mining
aitbc config profiles load --name mining

# Performance monitoring
aitbc monitor metrics --period 1h
aitbc monitor alerts add --name gpu-miner-offline --type miner_offline --threshold 90
```

## Next

- [2_registration.md](../../mining/2_registration.md) — Advanced registration options
- [3_job-management.md](../../mining/3_job-management.md) — Job acceptance and completion
- [5_gpu-setup.md](../../mining/5_gpu-setup.md) — GPU driver and CUDA setup
