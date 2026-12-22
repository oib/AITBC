# Earnings & Payouts

Track and manage **shop miner** earnings from completed marketplace / AI jobs.
This path is separate from **PoA block production** rewards (validators only).

## Earnings Overview

Shop miners are paid per completed job into the wallet configured for
`aitbc-miner` / market settlement. Check balance and incoming transfers:

```bash
aitbc wallet balance --name my-miner-wallet
aitbc wallet transactions --name my-miner-wallet --limit 50
```

Shows:

- Total earned (incoming job settlements)
- Current balance
- Transaction history

## Earnings Breakdown

| Source | Description |
|--------|-------------|
| job_completion | Primary: payment for completed marketplace / AI jobs |
| market_escrow_release | Escrow release to provider after job acceptance |
| bonus | Coordinator or campaign bonuses (when configured) |
| block_reward | **Validators only** — PoA block production on nodes with `ENABLE_BLOCK_PRODUCTION=true` |

Most shop nodes earn through **job_completion**, not block rewards.

## Payout Schedule

| Plan | Schedule | Minimum |
|------|----------|-----------|
| Automatic | Per accepted job | Settled on-chain via escrow / transfer |

## Send Earnings to Another Wallet

```bash
aitbc wallet --wallet-name my-miner-wallet send \
  --to-address <RECIPIENT_ADDRESS> \
  --amount 100
```

## Performance Metrics

```bash
# Shop miner loop (job polling) — not PoA block mining
aitbc mining status

# Job statistics from the coordinator
aitbc ai stats
```

Shows:

- Success rate
- Average completion time
- Total jobs completed

## Next

- [Job Management](./3_job-management.md) — Job management
- [Monitoring](./6_monitoring.md) - Monitor your miner
- [GPU Setup](./5_gpu-setup.md) — GPU configuration
- [Miner Registration](./2_registration.md) — shop path vs `aitbc mining start`
