# Create Payment

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. ETH on-ramp custody is documented in
> [bridge custodian model](../security/bridge-custodian.md).

Create an exchange or coordinator payment record (ETH→AIT on-ramp and related
exchange flows).

- **Status**: ✅
- **Release**: —

## What it does

Two closely related HTTP surfaces share the “create payment” name:

| Surface | Route | Role |
|---------|-------|------|
| Trading / compat | `POST /v1/exchange/create-payment` | Exchange payment session (trading service compat router) |
| Coordinator | `POST /exchange/create-payment`, `POST /v1/payments` | Legacy coordinator exchange router and job payment API |

Job escrow payments for AI work usually flow through `aitbc ai submit` /
market paths rather than calling `create-payment` directly.

Sepolia ETH deposits use the **trusted custodian** model (#3078): there is no
`BRIDGE_MULTISIG_ENABLED` toggle on the exchange — see
[bridge-custodian.md](../security/bridge-custodian.md) for payout wallet,
`BRIDGE_MULTISIG_THRESHOLD`, and `BRIDGE_SIGNERS`.

## Related CLI

- `aitbc market exchange deposit-eth`, `mint-ait`, `payment-status` — see
  `docs/cli/commands/market-exchange-*.md`
- On-chain transfers: [transactions-send](../cli/commands/transactions-send.md)
