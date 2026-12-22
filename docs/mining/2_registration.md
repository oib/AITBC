# Miner Registration

Register GPU capacity on the **shop / marketplace path** (market offers +
`aitbc-miner` job polling). This is separate from **PoA block mining**
(`aitbc mining start`), which only block producers need.

See [Miner quick start](../getting-started/mining/miner-quick-start.md) for the
five-minute path.

## Requirements

### Hardware Requirements

| Resource | Minimum | Recommended |
|----------|---------|-------------|
| GPU VRAM | 8GB | 16GB+ |
| RAM | 16GB | 32GB+ |
| Storage | 50GB | 100GB+ |
| Bandwidth | 10 Mbps | 100 Mbps |

### Supported GPUs

- NVIDIA V100 (16GB/32GB)
- NVIDIA A100 (40GB/80GB)
- NVIDIA RTX 3090 (24GB)
- NVIDIA RTX 4090 (24GB)

## Registration flow (recommended)

### 1. Discover local GPUs

```bash
aitbc gpu discover
aitbc gpu list-gpus
```

`aitbc gpu register` talks to the local **`aitbc-gpu`** service
(`POST /v1/gpu/register`) when you need the host inventory registered before
offers or on-chain steps.

```bash
aitbc gpu register --gpu-id my-miner-gpu-0
# optional JSON specs if auto-discovery is insufficient:
aitbc gpu register --gpu-id my-miner-gpu-0 --specs '{"model": "A100", "memory_gb": 80}'
```

### 2. On-chain provider record (marketplace earnings)

Shop providers typically register an on-chain GPU resource (pricing metadata for
matching and settlement):

```bash
aitbc gpu-onchain register \
  --gpu-id my-miner-gpu-0 \
  --miner-id my-miner \
  --model "A100" \
  --memory-gb 80 \
  --region us-east \
  --capabilities inference \
  --price-per-hour 0.10 \
  --wallet my-miner-wallet
```

### 3. Publish offers and run the miner service

List inference on the market (`aitbc market offer`, …) and start
`aitbc-miner` (systemd `aitbc-miner` on fleet shop nodes) so paid jobs are
polled and executed. PoA `aitbc mining start` is **optional** and only for
nodes that participate in the consensus mining loop.

## Verification

```bash
aitbc gpu-onchain query --gpu-id my-miner-gpu-0
aitbc mining status          # shop miner / optional PoA mining status
```

## Update or remove

```bash
aitbc gpu update --gpu-id my-miner-gpu-0 \
  --pricing '{"price_per_hour": "0.12", "max_concurrent": 8}'

aitbc gpu unregister --gpu-id my-miner-gpu-0
```

On-chain deregistration uses `aitbc gpu-onchain deregister` when you need to
retire the chain record (see `aitbc gpu-onchain --help`).

## Next

- [Job Management](./3_job-management.md) — Job management
- [Earnings](./4_earnings.md) — Earnings tracking
- [GPU Setup](./5_gpu-setup.md) — GPU configuration
