# aitbc.blockchain

RPC-facing blockchain service adapters (`BlockchainService`, factory) used by apps and CLI
clients. Operator-facing chain design and APIs:
[Blockchain documentation](../../docs/blockchain/0_readme.md).

Blockchain services for AITBC applications.

## Exports

- `BlockchainService` - Base blockchain service
- `RPCBlockchainService` - RPC-based blockchain service
- `BlockchainServiceFactory` - Factory for creating blockchain services

## Usage

```python
from aitbc.blockchain import BlockchainService, BlockchainServiceFactory
```
