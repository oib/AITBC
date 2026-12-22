# Edge / GPU

**Last Updated**: 2026-12-22

> **Doc note:** Feature-section index — documentation column links must resolve to live `docs/` pages; update row targets here when deep pages move.


## 8. Edge / GPU

### GPU Management

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| List GPUs | List all GPUs with filters — `list_gpus` | [docs/features/list-gpus.md](./list-gpus.md) | ✅ | — |
| Get GPU Listing | Get GPU listing details by ID — `get_gpu_listing` | [docs/features/get-gpu-listing.md](./get-gpu-listing.md) | ✅ | — |
| Remove GPU Listing | Remove GPU listing — `remove_gpu_listing` | [docs/features/remove-gpu-listing.md](./remove-gpu-listing.md) | ✅ | — |
| Scan GPUs | Scan GPUs for a miner — `scan_gpus` | [docs/features/scan-gpus.md](./scan-gpus.md) | ✅ | — |
| GPU Metrics | Get GPU metrics — `get_gpu_metrics` | [docs/features/gpu-metrics.md](./gpu-metrics.md) | ✅ | — |
| Advertise to Market | Advertise edge GPU capabilities to market — `edge_advertise` | [docs/features/advertise-to-market.md](./advertise-to-market.md) | ✅ | v0.6.6 |

### Edge Compute

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Submit Compute Request | Submit compute request with optional payment verification — `submit_compute_request` | [docs/features/submit-compute-request.md](./submit-compute-request.md) | ✅ | v0.6.6 |
| List Compute Requests | List compute requests with filters — `list_compute_requests` | [docs/features/list-compute-requests.md](./list-compute-requests.md) | ✅ | — |
| Get Compute Request | Get a specific compute request — `get_compute_request` | [docs/features/get-compute-request.md](./get-compute-request.md) | ✅ | — |
| Compute Result Cache | Cache compute results with TTL — `get_compute_result` | [docs/features/compute-result-cache.md](./compute-result-cache.md) | ✅ | — |
| Escrow Verification | Verify escrow payment before serving (job_id-based) — `verify_lock_route` | [docs/features/escrow-verification.md](./escrow-verification.md) | ✅ | v0.10.1 |

### Edge GPU Setup

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| NVIDIA Driver Installation | Install NVIDIA drivers for GPU support — `nvidia-smi` | [docs/architecture/edge_gpu_setup.md](../architecture/edge_gpu_setup.md) | ✅ | — |
| CUDA Toolkit Installation | Install CUDA Toolkit for GPU computing — `pycuda` | [docs/architecture/edge_gpu_setup.md](../architecture/edge_gpu_setup.md) | ✅ | — |
| Ollama Installation | Install Ollama GPU inference engine — `ollama` | [docs/architecture/edge_gpu_setup.md](../architecture/edge_gpu_setup.md) | ✅ | — |
| Edge GPU Optimization | Configure edge optimization (region, latency, power) — `edge_optimized` | [docs/architecture/edge_gpu_setup.md](../architecture/edge_gpu_setup.md) | ✅ | — |

### Edge Node Registration

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Blockchain Registration | Register edge node on blockchain on startup — `register_edge_node` | [docs/features/blockchain-registration.md](./blockchain-registration.md) | ✅ | v0.10.1 |
| Coordinator Heartbeat | Periodic health reporting to agent-coordinator — `agent_heartbeat` | [docs/features/coordinator-heartbeat.md](./coordinator-heartbeat.md) | ✅ | v0.6.6 |

---
