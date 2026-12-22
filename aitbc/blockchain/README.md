# aitbc.blockchain

High-level blockchain interaction layer: typed dataclasses for blocks, transactions,
and accounts, plus service abstractions and an async RPC client aimed at the
`aitbc-blockchain-node` HTTP API. Apps and CLI code use this module instead of
hand-rolling RPC URLs and response parsing.

Operator-facing chain design and RPC contracts:
[Blockchain documentation](../../docs/blockchain/0_readme.md).

## Status

**root package module** — library code inside the editable monorepo `aitbc` package.

## Description

This package groups three concerns:

1. **`blockchain_service.py`** — `BlockchainService` ABC, `RPCBlockchainService`
   (uses `aitbc.network.AITBCHTTPClient`), and `BlockchainServiceFactory` for
   constructing the RPC-backed implementation.
2. **`rpc_client.py`** — `BlockchainClient`, a shared async `httpx` wrapper for
   core node routes (`/rpc/height`, `/rpc/account/{address}`, `/rpc/transaction`,
   etc.). Services with extra RPC needs subclass this type.
3. **Signed RPC helpers** — `dispute_auth.py` and `mining_auth.py` build and verify
   canonical signed payloads for dispute and mining routes (imported directly; not
   re-exported from `__init__.py`).

The module does not implement consensus or storage; it talks to a running node.

## Stack placement

```
apps/*, cli/*  →  aitbc.blockchain  →  aitbc.network  →  blockchain-node :RPC
```

On-chain governance transaction shapes are handled in chain apps and CLI; this layer
focuses on generic account/block/tx access. Governance flows:
[docs/governance/01-ARCHITECTURE.md](../../docs/governance/01-ARCHITECTURE.md).

## Development

Use `/opt/aitbc/venv/bin/python` on dev nodes; ensure `PYTHONPATH` includes the
repo root so `import aitbc.blockchain` resolves. Local pre-commit mypy expects
`PYTHON=/opt/aitbc/venv/bin/python` when committing from a worktree.

## Public API

Re-exported from `aitbc.blockchain`:

| Symbol | Role |
|--------|------|
| `BlockchainService` | Abstract service interface |
| `RPCBlockchainService` | HTTP/RPC implementation |
| `BlockchainServiceFactory` | Factory for RPC service instances |
| `BlockchainClient` | Async low-level RPC client (`rpc_client`) |

Leaf modules: `dispute_auth`, `mining_auth`.

## Usage

```python
from aitbc.blockchain import BlockchainServiceFactory, BlockchainClient

service = BlockchainServiceFactory.create_rpc_service(base_url="http://127.0.0.1:8080")
client = BlockchainClient()
```

## Related documentation

- [Blockchain API reference](../../docs/blockchain/10_api-blockchain.md)
- [Component READMEs (aitbc/)](../../docs/README.md#component-readmes)
- [packages/](../../packages/README.md)

---
*Last updated: 2026-12-22*
