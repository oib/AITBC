# Exchange Rates

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [crosschain-rates](../cli/commands/crosschain-rates.md),
> [market-exchange-price](../cli/commands/market-exchange-price.md), and
> [exchange-island-rates](../cli/commands/exchange-island-rates.md).

Read configured swap / bridge rates and ETH↔AIT reference prices.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc crosschain rates
aitbc market exchange price
aitbc exchange-island rates
```

Coordinator and trading services expose `GET /v1/exchange/rates` for API
clients; bridge monitor stores oracle inputs on payout rows for audit.

## Related

- [7-trading](./7-trading.md)
