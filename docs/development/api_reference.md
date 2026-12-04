# API Reference - Edge Computing & ML Features

Coordinator-api edge-GPU and ML endpoints. The canonical machine-readable
spec is the generated OpenAPI snapshot at
`docs/api/coordinator-api-openapi.json`.

## Edge GPU Endpoints

The edge-GPU router is mounted at `/v1/edge-gpu` (not `/v1/market/edge-gpu`).

### GET /v1/edge-gpu/profiles

List this node's detected GPUs as consumer-grade profiles. The handler takes
no filter parameters — it returns whatever `nvidia-smi` reports.

**Response:**

```json
{
  "profiles": [
    {
      "gpu_id": "0",
      "gpu_model": "RTX 3060",
      "architecture": "NVIDIA",
      "memory_gb": 12,
      "edge_optimized": true
    }
  ],
  "total": 1
}
```

### POST /v1/edge-gpu/discover

Discover this node's edge GPUs for the calling miner. Requires a miner
credential; the `miner_id` query parameter must match the authenticated
miner's `sub` claim. Nothing is persisted — the response echoes this host's
`nvidia-smi` inventory.

**Query Parameters:**

- `miner_id` (required): Miner ID — must equal the authenticated miner.

**Response:**

```json
{
  "miner_id": "miner_123",
  "gpus": [{"gpu_id": "0", "name": "RTX 3060"}],
  "registered": 1,
  "edge_optimized": 1
}
```

### GET /v1/edge-gpu/metrics

Metrics for all detected GPUs (utilization, memory used, temperature).

### GET /v1/edge-gpu/metrics/{gpu_id}

Metrics for one GPU. Returns `{"gpu_id": ..., "error": ...}` when the GPU is
not found or `nvidia-smi` is unavailable.

### POST /v1/edge-gpu/metrics

Submit GPU metrics — **not implemented**; returns HTTP 501.

### POST /v1/edge-gpu/optimize

Optimize an ML inference request — **not implemented**; returns HTTP 501.
Query parameters: `gpu_id`, `model_name`.

## ML ZK Proof Endpoints

The legacy ML prove and verify POST endpoints return HTTP 410. The
experimental circuits do not bind a proof to a specific model, input, or
training run. GET /v1/ml-zk/circuits returns an empty list. Job receipt ZK
verification and FHE are unchanged.

### POST /v1/fhe/inference

Perform ML inference on encrypted data using FHE (mounted under `/v1/fhe`,
not `/v1/ml-zk`). Requires an existing FHE context and an encrypted payload
created via `/v1/fhe/context/generate` and `/v1/fhe/encrypt`.

**Request:**

```json
{
  "context_id": "ctx_...",
  "encrypted_input_id": "enc_...",
  "model": {"weights": [[0.1, 0.2, 0.3, 0.4]], "biases": [0.5]}
}
```

Other FHE routes: `POST /v1/fhe/context/generate`, `POST /v1/fhe/encrypt`,
`POST /v1/fhe/decrypt`, `POST /v1/fhe/add`, `POST /v1/fhe/multiply-scalar`,
`GET /v1/fhe/context/{context_id}`, `GET /v1/fhe/health`.

## Error Codes

### Edge GPU Errors

- `400`: Invalid parameters
- `403`: `miner_id` does not match the authenticated miner
- `404`: GPU not found
- `501`: Endpoint not implemented (`POST /metrics`, `POST /optimize`)

### ML ZK Errors

- `400`: Invalid proof parameters
- `404`: Context or encrypted payload not found
- `410`: Retired ML proof endpoints (prove/verify)
- `500`: Proof generation/verification failed
