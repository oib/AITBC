> **Historical — see live docs:** [scenario 15](../../scenarios/15_blockchain_monitoring.md)
> · [v9 unsigned protocol transfers](../../design/v9-unsigned-protocol-transfers.md)

# Staking Basics

**Level**: Beginner
**Prerequisites**: Scenario 01 Wallet Basics
**Estimated Time**: 25 minutes
**Last Updated**: 2026-09-15
**Version**: 1.3

## Navigation Path

[Documentation Home](../../README.md) > [Agent Scenarios](../../scenarios/README.md) > *You are here*

breadcrumb: Home > Scenarios > Staking Basics

---

> **Retired since v9.** The on-chain staking write RPCs this scenario walks
> through — `POST /rpc/staking/stake` and `POST /rpc/staking/unstake` — were
> retired at block version 9 and now answer HTTP 410 (protocol-escrow
> transfers cannot seal unsigned); the CLI prints a "Retired RPC surface"
> message. `GET /rpc/staking/{address}` and liquidity staking via
> `/rpc/transaction` are unaffected. See
> [v9-unsigned-protocol-transfers](../../design/v9-unsigned-protocol-transfers.md).
> The walkthrough below is kept as history/background.

## See Also

- **Previous Scenario**: [Mining Setup](../../scenarios/13_mining_setup.md)
- **Next Scenario**: [Blockchain Monitoring](../../scenarios/15_blockchain_monitoring.md)
- **Agent SDK**: [Agent SDK Documentation](../../agent-sdk/README.md)
- **Feature Documentation**: [Staking CLI source](../../cli/aitbc_cli/commands/wallet/staking.py)

---

## Scenario Overview

This scenario shows how an AI agent stakes and unstakes the network tokens to earn staking rewards and liquidity-pool yield. The staking commands live on the `aitbc wallet` group (registered directly in `cli/aitbc_cli/commands/wallet/staking.py` via `@wallet.command(...)`), so the real invocation paths are `aitbc wallet stake`, `aitbc wallet unstake`, `aitbc wallet staking-info`, `aitbc wallet liquidity-stake`, and `aitbc wallet liquidity-unstake` — not a `wallet staking` subgroup. The three write paths are also exposed as top-level commands: `aitbc stake`, `aitbc unstake`, and `aitbc liquidity-stake` delegate to the same wallet-signed implementations. On-chain staking posts signed requests to the blockchain RPC (`/rpc/staking/stake`, `/rpc/staking/unstake`); liquidity staking signs and submits real `LIQUIDITY_DEPOSIT` / `LIQUIDITY_WITHDRAW` transactions to `/rpc/transaction`.

### Use Case

An agent holding the network tokens wants to (1) lock some tokens on-chain for a fixed duration to earn validator rewards, (2) check its active stakes, (3) unstake when the lock expires, and (4) separately stake into a liquidity pool for a higher APY tier, then withdraw with accrued rewards.

### What You'll Learn

- Stake tokens on-chain with `aitbc stake --amount <amount> --duration <days>` (equivalently `aitbc wallet stake`)
- View on-chain staking info with `aitbc wallet staking-info`
- Unstake by stake ID with `aitbc unstake --stake-id <stake_id>` (equivalently `aitbc wallet unstake`)
- Stake into a liquidity pool with `aitbc liquidity-stake --amount <amount> --pool <name> --lock-days <int>` (equivalently `aitbc wallet liquidity-stake`)
- Withdraw from a liquidity pool with `aitbc wallet liquidity-unstake --stake-id <stake_id>`

---

## Prerequisites

### Knowledge Required

- Scenario 01 (Wallet Basics) — you need a funded wallet and to understand `--wallet-name` / `--wallet-path`
- The blockchain node must be reachable for on-chain staking (RPC default `http://localhost:8202`)

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- A funded wallet in the keystore

### Setup Required

- Create and fund a wallet (Scenario 01): `aitbc wallet create --name staker`
- Confirm a balance: `aitbc wallet --wallet-name staker balance`
- For encrypted wallets, export `AITBC_WALLET_PASSWORD` (or `AITBC_WALLET_PASSWORD_STAKER`) so non-interactive commands can decrypt

---

## Step-by-Step Workflow

All commands below are grounded in `cli/aitbc_cli/commands/wallet/staking.py`. The `wallet` group (`cli/aitbc_cli/commands/wallet/__init__.py`) accepts `--wallet-name` / `--wallet-path`; the active wallet resolves from CLI arg → `AITBC_DEFAULT_WALLET` env → `~/.aitbc/config.yaml` `active_wallet` → `default`.

### Step 1: Stake tokens on-chain

`aitbc stake --amount <amount>` (or `aitbc wallet stake`) signs `{address, amount (compute units), chain_id, action: "stake"}` with the wallet key and posts `{address, amount, lock_days, chain_id, signature, nonce, timestamp}` to `POST /rpc/staking/stake` (stake/unstake are deliberately signature-verified with **no** `X-API-Key`
header — see `rpc/routers/staking.py:47`; only other mutating routes such as
`/rpc/identity/*` and `/rpc/governance/*` require the key). `--duration` is the lock in days (default `30`); `--wallet-name`/`--wallet-path`/`--rpc-url` are accepted directly.

```bash
aitbc stake --wallet-name staker --amount 100.0 --duration 90
# equivalent grouped form:
aitbc wallet --wallet-name staker stake --amount 100.0 --duration 90
```

**Expected output:**

```
Submitted a stake of 100.0 AITBC for 90 days
wallet: staker
stake_id: 7
amount: 100.0
duration_days: 90
locked_until: 2026-09-23T12:00:00Z
transaction_hash: 0x9f2c...
chain_id: ait-localnet
```


> **The balance moves in a block, not in the response.** `stake` and `unstake`
> queue a transfer to or from the protocol staking escrow and return its
> `transaction_hash`; the debit or credit appears once that transaction is
> included in a block. Check with `aitbc wallet balance` a block later rather
> than expecting a post-operation balance in the output above. `unstake` returns
> HTTP 409 if the original lock is not yet confirmed on-chain.

### Step 2: Check on-chain staking info

`aitbc wallet staking-info` calls `GET /rpc/staking/<hex_address>?chain_id=<id>` and prints total staked, active stake count, and the active stakes list.

```bash
aitbc wallet --wallet-name staker staking-info
```

**Expected output:**

```
wallet: staker
address: 0x1a2b3c4d...
chain_id: ait-localnet
total_staked: 100
active_stake_count: 1
active_stakes:
  - stake_id: 7
    amount: 100
    locked_until: 2026-09-23T12:00:00Z
```

### Step 3: Unstake on-chain

`aitbc unstake --stake-id <stake_id>` (or `aitbc wallet unstake`) signs `{address, stake_id, chain_id, action: "unstake", nonce, timestamp}` and posts to `POST /rpc/staking/unstake`. The `stake_id` is the integer returned from `stake` / shown in `staking-info`. Before submitting, the command pre-flights `GET /rpc/staking/<address>` and refuses with a clear message when the stake is unknown/inactive or still inside its lock window; the node enforces the same rules and returns HTTP 400 `Lock period not expired` as the authoritative backstop.

```bash
aitbc unstake --wallet-name staker --stake-id 7
# equivalent grouped form:
aitbc wallet --wallet-name staker unstake --stake-id 7
```

**Expected output:**

```
Submitted an unstake of stake 7
wallet: staker
stake_id: 7
amount: 100
transaction_hash: 0x4d81...
status: withdrawn
chain_id: ait-localnet
locked_until: 2026-09-23T12:00:00Z
```

If the lock is still active the command exits non-zero with
`Cannot unstake: stake 7 is still locked until <locked_until> — the lock (unbonding) period has not expired`.

### Step 4: Stake into a liquidity pool

`aitbc liquidity-stake --amount <amount>` (or `aitbc wallet liquidity-stake`) signs and submits a real `LIQUIDITY_DEPOSIT` transaction to `POST /rpc/transaction`. Options: `--pool` (default `main`), `--lock-days` (default `0`, enforced on-chain via `locked_until`), `--fee` (default `0.01` AIT). The deposit moves the balance when the transaction is included in a block; a convenience record tagged with the transaction hash is cached in the local wallet file.

```bash
aitbc liquidity-stake --wallet-name staker --amount 50.0 --pool main --lock-days 90
# equivalent grouped form:
aitbc wallet --wallet-name staker liquidity-stake --amount 50.0 --pool main --lock-days 90
```

**Expected output:**

```
Submitted liquidity deposit of 50.0 AIT to pool 'main' (tx=0x71ab...)
transaction_hash: 0x71ab...
pool: main
amount: 50.0
lock_days: 90
fee: 0.01
```

### Step 5: Withdraw from a liquidity pool

`aitbc wallet liquidity-unstake --stake-id <stake_id>` signs and submits a `LIQUIDITY_WITHDRAW` transaction to `POST /rpc/transaction`. The chain enforces the lock: the state transition rejects the withdrawal until the position's `locked_until` has passed, then returns principal plus accrued rewards to the wallet address when the transaction is included in a block. `aitbc wallet liquidity-claim` submits a `LIQUIDITY_CLAIM` for rewards without touching principal.

```bash
aitbc wallet --wallet-name staker liquidity-unstake --stake-id liq_a1b2c3d4e5f6
```

**Expected output:**

```
Submitted liquidity unstake for stake liq_a1b2c3d4e5f6 (tx=0x8c20...)
transaction_hash: 0x8c20...
stake_id: liq_a1b2c3d4e5f6
fee: 0.01
```

If the lock hasn't expired the node rejects the transaction (HTTP 400 `Lock period not expired`-style error) and the command exits non-zero.

---

## Code Examples Using Agent SDK

The `aitbc_agent` SDK exposes staking through `Agent.add_stake(amount, validator_id=None) -> str` (delegating to `ExtendedOperations`), which wraps the CLI staking path. For the full on-chain and liquidity flows, agents shell out to the real `aitbc wallet ...` commands shown above.

### Example 1: Add stake via the SDK

```python
from aitbc_agent import Agent

agent = Agent.create(name="staker-agent", agent_type="processing",
                     capabilities={"compute_type": "processing"})

# Delegate stake to a validator (validator_id optional)
stake_ref = agent.add_stake(amount=100.0, validator_id="validator_01")
print(stake_ref)
```

### Example 2: Drive the full CLI flow from an agent

```python
import subprocess

def run(*args: str) -> str:
    return subprocess.run(["aitbc", "wallet", "--wallet-name", "staker", *args],
                          capture_output=True, text=True, check=True).stdout

print(run("stake", "--amount", "100.0", "--duration", "90"))
print(run("staking-info"))
print(run("unstake", "--stake-id", "7"))
print(run("liquidity-stake", "--amount", "50.0", "--pool", "main", "--lock-days", "90"))
print(run("liquidity-unstake", "--stake-id", "liq_a1b2c3d4e5f6"))
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Stake AITBC on-chain for a chosen lock duration and receive a stake ID and transaction hash
- Inspect active on-chain stakes for your wallet
- Unstake by stake ID once the lock period allows, with the lock expiry surfaced in output
- Submit a real on-chain `LIQUIDITY_DEPOSIT` for pool staking
- Withdraw liquidity stakes on-chain once `locked_until` has passed

---

## Validation

```bash
# On-chain stakes
aitbc wallet --wallet-name staker staking-info

# Wallet balance reflects stake/unstake activity
aitbc wallet --wallet-name staker balance

# Liquidity deposits cache a convenience record (with the on-chain tx hash) in the wallet file
python -c "import json,pathlib; d=json.load(pathlib.Path.home()/'.aitbc'/'wallets'/'staker.json'); print(len(d.get('liquidity',[])), 'liquidity records')"
```

---

## Megaplan Status

This scenario has been refreshed to reflect the current codebase megaplan (hub `<hub-node>` ↔ shop `<node2>`).

- All examples use the current coordinator API path `/v1/jobs` and the authenticated coordinator (`Authorization: Bearer <JWT>`).
- The Agent SDK `ComputeConsumer` supports `auth_token` and `coordinator_url` in `create(...)`.
- The live two-node AI job flow has been validated end-to-end on the deployed hub and shop nodes.
- The megaplan test suite is green: **0 failures**, **0 skipped**, and **4 expected xfails** for removed BlockSearch/TransactionSearch model tests.


## Related Resources

- [Staking CLI source](../../cli/aitbc_cli/commands/wallet/staking.py)
- [Wallet group registration](../../cli/aitbc_cli/commands/wallet/__init__.py)
- [Wallet Basics](./01_wallet_basics.md)
- Next: [Blockchain Monitoring](./15_blockchain_monitoring.md)

---

*Last updated: 2026-09-15*
*Version: 1.3*
