# Wallet Balance/Info

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. On-chain balances use wallet CLI; exchange custodian floats use
> trading HTTP.

Get exchange custodian wallet balance metadata (ETH float / bridge payouts).

- **Status**: ✅
- **Release**: —

## What it does

On-chain operator wallets:

```bash
aitbc wallet balance
aitbc wallet info
```

Exchange **custodian** balance endpoints (trading service, wallet-daemon
base URL) are HTTP-only today:

- `GET /v1/exchange/wallet/balance`
- `GET /v1/exchange/wallet/info`

Cross-chain wallet views also exist at coordinator
`GET /v1/cross-chain/wallets/{wallet_address}/balance`. Bridge float auditing
uses `aitbc wallet bridge-float` (see [9-wallet](./9-wallet.md)).

## Related

- [7-trading](./7-trading.md) — Wallet Balance/Info row
- CLI: [wallet-balance](../cli/commands/wallet-balance.md),
  [wallet-info](../cli/commands/wallet-info.md),
  [market-exchange-status](../cli/commands/market-exchange-status.md)
