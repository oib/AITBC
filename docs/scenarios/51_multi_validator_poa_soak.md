# Multi-Validator PoA Soak

**Level**: Advanced
**Prerequisites**: [Scenario 15 Blockchain Monitoring](./15_blockchain_monitoring.md), [Scenario 17 Governance Voting](./17_governance_voting.md)
**Estimated Time**: 30 minutes
**Last Updated**: 2026-11-21
**Version**: 1.1

**Legs**: 15

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Multi-Validator PoA Soak

---

## See Also

- **Previous Scenario**: [Scenario 50](./50_default_shop_offers.md) (retired scenario 49 auto-reinvest was archived; live reinvest: [scenario 71](./71_reinvest_policy.md))
- **Feature Documentation**: [Multi-Validator PoA source](../../apps/blockchain-node/src/aitbc_chain/consensus/multi_validator_poa.py)
- **Closed cycle**: [DESIGN_CYCLE.md](../DESIGN_CYCLE.md) P1.4

---

## Scenario Overview

This scenario runs a local, short-duration soak of the `MultiValidatorPoA` consensus path before it is enabled in production. It verifies that multiple validators can rotate proposers, produce signed blocks, and survive a temporary partition, while confirming the single-proposer fallback still works when `MULTI_VALIDATOR_CONSENSUS_ENABLED=false`.

> **Operator play:** This scenario is an operator-driven validation of a consensus upgrade. It must pass on a test/staging node before `MULTI_VALIDATOR_CONSENSUS_ENABLED` is flipped in `/etc/aitbc/blockchain.env` on the live hub or shop.

### Use Case

The live network currently runs single-proposer PoA (`PROPOSER_ID` from `blockchain.env`). Enabling `MultiValidatorPoA` requires a configured validator set, per-validator signing keys, and a successful soak. This play exercises the code without changing the live default.

### What You'll Learn

- How to configure `VALIDATOR_SET` and validator signing keys for a local node
- How to enable `MULTI_VALIDATOR_CONSENSUS_ENABLED` for a local soak
- How to submit transactions and observe proposer rotation
- How to run the included soak tests and read the proposer-switch metric
- Why the live `blockchain.env` still disables multi-validator consensus by default

---

## Prerequisites

### Knowledge Required

- Single-proposer PoA vs. round-robin multi-validator consensus
- How `blockchain.env` overrides `config.py` defaults

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- `pytest` and the blockchain-node test dependencies

### Setup Required

- A local or staging blockchain-node checkout, not the live hub/shop
- Three local wallets/keys to act as validators (do not use live wallets)

---

## Step-by-Step Workflow

### Step 1: Configure a local validator set

Create or edit a local environment file (do not edit `/etc/aitbc/blockchain.env` on the live nodes):

```bash
# /tmp/multi-validator-soak.env
MULTI_VALIDATOR_CONSENSUS_ENABLED=true
VALIDATOR_SET='[{"address":"0xvalidator1...","stake":"1000"},{"address":"0xvalidator2...","stake":"1000"},{"address":"0xvalidator3...","stake":"1000"}]'
VALIDATOR_KEYS='{"0xvalidator1...":"0xkey1...","0xvalidator2...":"0xkey2...","0xvalidator3...":"0xkey3..."}'
PROPOSER_KEY=0xkey1...
```

Generate wallets with `aitbc wallet create --name mv-soak-1` if you need fresh addresses. Use the private keys from the wallet backups.

### Step 2: Run the unit and soak tests

From the repo root:

```bash
cd /opt/aitbc
PYTHONPATH=/opt/aitbc/apps/blockchain-node/src:/opt/aitbc/packages/py \
  python3 -m pytest apps/blockchain-node/tests/consensus/test_multi_validator_poa.py \
                   apps/blockchain-node/tests/consensus/test_multi_validator_poa_soak.py \
                   apps/blockchain-node/tests/consensus/test_pbft.py \
                   -q --override-ini="addopts="
```

**Expected output:** all tests pass. The soak test runs 1000 rounds of proposer selection with partition simulation.

### Step 3: Start a local node with multi-validator enabled

```bash
cd /opt/aitbc
source /tmp/multi-validator-soak.env
python3 -m aitbc_chain.main
```

Watch `journalctl` or the node log for messages like:

```text
[PROPOSE] Selected proposer 0xvalidator2... for height 42
[PROPOSE] Selected proposer 0xvalidator3... for height 43
```

### Step 4: Submit a test job and observe rotation

In another terminal, with the local node API on `http://localhost:8202`:

```bash
aitbc wallet create --name soak-wallet
# --to-address accepts a wallet name; the password comes from the keyring,
# AITBC_WALLET_PASSWORD, a TTY prompt, or --password-file/--password-stdin
# for scripts (--password is deprecated: visible in process lists/history)
aitbc wallet --wallet-name genesis send --to-address soak-wallet --amount 1000 --password-file /path/to/genesis.pw
aitbc ai submit --prompt "multi-validator soak" --wallet soak-wallet --payment 1 --offer-id <offer>   # paid jobs without --offer-id abort: "provider_address is required"
```

Query block status and check the proposer changes across heights:

```bash
aitbc blockchain status
aitbc monitor metrics
```

Look for `poa_proposer_switches_total` increasing and `poa_blocks_proposed_total_*` split across validators.

> **Descoped 21 Nov 2026 (operator ruling):** the literal single-proposer
> fallback leg was exercised sandbox-side on the A2 `aitbc-test-*` mesh —
> flipping `MULTI_VALIDATOR_CONSENSUS_ENABLED=false` there would make all
> four validators believe they are the sole proposer (guaranteed
> equivocation), so a dedicated single-node chain would be required for
> literal evidence. The flag-off path is the previously-running
> single-proposer code and is accepted as covered indirectly. Live
> evidence for the rest of the scenario: 68 soak tests @`037369aa6`,
> 500-block rotation = 125×4 validators, partition drill (nft isolation,
> no fork, 5s resync) — `aitbc-test/evidence/s51-partition-20261121/`.

### Step 5: Confirm single-proposer fallback when disabled (descoped)

> See the descope note above — retained for reference only.

```bash
MULTI_VALIDATOR_CONSENSUS_ENABLED=false python3 -m aitbc_chain.main
```

Blocks should resume with the configured `PROPOSER_ID` and the same chain state.

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 6: Show gossip topics

Lists the gossip topics the node participates in.

```bash
aitbc network gossip --topics
```

### Step 7: Check heartbeats

Extends the node's subscriber lease. It needs an active subscription: run
Step 10 (`aitbc network subscribe`) first, otherwise it refuses with
`Subscriber not found or lease expired` (exit 2). Likewise `lease-status` in
Step 8 reports `valid: False` until the node has subscribed.

```bash
aitbc network heartbeat
```

### Step 8: Check lease status

Reads the proposer lease state.

```bash
aitbc network lease-status
```

### Step 9: List subscribers

Lists nodes subscribed to the network event feed.

```bash
aitbc network subscribers
```

### Step 10: Subscribe to network events

Streams network events for a bounded duration. `--chain-id` is required
unless `SUPPORTED_CHAINS` in `/etc/aitbc/node.env` already names the chain
(the live fleet chain id is `bc-2` — see scenario 15):

```bash
aitbc network subscribe --chain-id bc-2 --duration 30
```

### Step 11: Test a peer connection

Probes connectivity to a peer — the peer's node API base (port **8202**,
see Step 4) answers `/health`:

```bash
aitbc network test --peer http://node1.example:8202
```

### Step 12: Show sync status

Reports sync lag against the hub.

```bash
aitbc sync status
```

### Step 13: Run a bulk sync import

Bulk-imports blocks from a source node — `--source` is the node's bare API
base (it appends `/rpc/head` and `/rpc/blocks-range` itself):

Cost: 0 units — data import only.

```bash
aitbc sync bulk --source http://hub.example:8202
```

### Step 14: Force sync from a peer

`aitbc network force-sync --peer-url http://node1.example:8202 --admin-private-key 0xK` is forces resync via the admin key — key operation.

Replayed 21 Dec 2026 on the isolated soak node (never on a live chain). Needs:

- the node's `BRIDGE_ADMIN_ADDRESSES` to name the admin address (a throwaway
  key is enough on an isolated chain) — otherwise the request is refused
  `no bridge_admin_addresses configured on this node`;
- `BLOCKCHAIN_RPC_API_KEY` set on the node — otherwise HTTP 503 `Escrow RPC is
  not configured for authentication`;
- a **non-loopback** peer URL: a `127.0.0.1` peer is refused (400 `Peer URL
  resolves to a forbidden address`, SSRF guard), so bind the peer's RPC to its
  LAN address.

Expected: `success True`, `synced_blocks` and `target_height` equal to the
peer's block count.

### Step 15: Set the sync source

`aitbc network set-sync-source --url http://hub.example:8202` is rewrites the node's sync-source env and restarts — env/service control.

Replayed 21 Dec 2026 against the soak env file only:

```bash
aitbc network set-sync-source --url http://<peer>:8202 --env-file /root/mvpoa-soak.env --no-restart
```

Always pass `--env-file` and `--no-restart` on a sandbox. Without them the
command edits the host's node env and restarts its systemd units. Expected: the
JSON lists the four updated keys (`DEFAULT_PEER_RPC_URL`,
`HUB_BLOCKCHAIN_RPC_URL`, `BLOCKCHAIN_RPC_URL`, `HUB_DISCOVERY_URL`) and
`"restart": false`. The restart path is not covered by this replay.

---

## Validation

- Unit and soak tests pass: the Step 2 `pytest` invocation over
  `apps/blockchain-node/tests/consensus` reports all green — assert on
  the `passed` summary, not a pinned count (the suite grows; it was 50
  when this line was written and 68 by the 16 Dec replay).
- Local block production shows at least two distinct proposers over 50 blocks.
- `poa_proposer_switches_total` > 0 in the metrics endpoint (`http://localhost:9009/metrics`).
- ~~Reverting `MULTI_VALIDATOR_CONSENSUS_ENABLED=false` returns the node to single-proposer without corrupting the chain.~~ **Descoped 21 Nov 2026** — see Step 5 note.

---

## Cleanup

- Stop the local node.
- Remove `/tmp/multi-validator-soak.env`.
- Do not commit local wallet backups.

---

## Important: live enablement

The live `/etc/aitbc/blockchain.env` on `<node2>` and `<hub-node>` contains:

```text
MULTI_VALIDATOR_CONSENSUS_ENABLED=false
```

Do **not** change this on the live nodes until:

1. This scenario (or equivalent staging soak) passes on identical hardware and network conditions.
2. A `VALIDATOR_SET` and `VALIDATOR_KEYS` mapping are generated for the live validator set.
3. All validators are reachable over the P2P/gossip backend.
4. The operator has a rollback plan to set `MULTI_VALIDATOR_CONSENSUS_ENABLED=false` and restart.

After live enablement, `PoAProposer` will stop using the single `PROPOSER_ID` and rotate through the configured validator set.
