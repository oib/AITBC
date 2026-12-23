# Dispute Resolution Contract

> **Skeleton stub** — the source file it points to is
> authoritative for signatures and behavior.

Dispute Resolution Smart Contract

## Implementation Details

- `DisputeStatus`
- `DisputeType`
- `Dispute`
- `Evidence`
- `ArbitrationVote`
- `DisputeResolutionContract` — In-memory implementation of Dispute Resolution contract

## Examples

Python contract source: [`apps/blockchain-node/src/aitbc_chain/contracts/dispute_resolution.py`](../../apps/blockchain-node/src/aitbc_chain/contracts/dispute_resolution.py)

## Operational Notes

- This is an in-memory Python implementation used by the blockchain-node RPC layer.
- Arbitration panel rule (#5181): the panel is the current arbitrator set at
  every moment — only votes of current arbitrators count, each arbitrator's
  latest, and resolution is recounted after every vote and after every
  authorize/revoke. A revoked arbitrator's sealed votes stop counting at the
  revocation; an arbitrator added mid-dispute must vote before resolution.
- See [`docs/api/blockchain-node-openapi.json`](../../docs/api/blockchain-node-openapi.json) for related RPC endpoints.
