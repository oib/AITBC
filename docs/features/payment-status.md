# Payment Status

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. ETH on-ramp and exchange payments are covered under
> [create-payment](./create-payment.md).

Track exchange-bridge payment state and related escrow/settlement status.

- **Status**: ✅
- **Release**: —

## What it does

There is no standalone `aitbc … payment-status` subcommand — use the exchange
and transaction CLIs against the trading/coordinator HTTP APIs:

```bash
aitbc market exchange list-deposits
aitbc market exchange status
aitbc transactions status --tx-hash <hash>
```

HTTP surfaces:

| Surface | Route | Role |
|---------|-------|------|
| Trading | `GET /v1/exchange/payment-status/{payment_id}` | Exchange payment session status |
| Coordinator | `GET /v1/exchange/payment-status/{payment_id}` | Legacy exchange router mirror |
| Trading | `GET /v1/trading/inter-chain/{trade_id}/status` | Cross-chain trade settlement |

AI job escrow payment fields appear on `aitbc ai status` / `aitbc market jobs`.

## Related

- [7-trading](./7-trading.md) — exchange & payments section
- CLI: [market-exchange-list-deposits](../cli/commands/market-exchange-list-deposits.md),
  [transactions-status](../cli/commands/transactions-status.md),
  [create-payment](./create-payment.md)
