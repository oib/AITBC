# AITBC CLI

Command-line interface for the AITBC network.

## Installation

```bash
pip install ./cli
aitbc --help
```

## Group catalog

| Group | Description | Key subcommands |
|-------|-------------|-----------------|
| `account` | Account information and management | `get`, `list` |
| `auth` | Authentication and session management | `login`, `logout`, `status` |
| `agent` | Agent SDK management commands | `capabilities`, `config-export`, `config-get`, `config-import`, `config-set`, `config-validate`, `create`, `discover`, `get-identity`, `inbox`, `list`, `register`, `register-identity`, `status`, `subscribe`, `verify-identity`, `workflow` |
| `agent-comm` | Cross-chain agent communication commands | `collaborate`, `discover`, `list`, `monitor`, `network`, `receive`, `register`, `reputation`, `send`, `status` |
| `agent-msg` | Agent messaging commands (ping, send, receive, peers, request-coins). | `peers`, `ping`, `receive`, `request-coins`, `send` |
| `agent-task` | Paid agent-to-agent task delegation (negotiation + escrow). | `attest`, `hire`, `result`, `resume`, `status` |
| `agent-wallet` | Agent-owned wallet, staking, and rebalancing commands. | `balance`, `rebalance`, `stake` |
| `ai` | AI job submission and inspection | `accept`, `cancel`, `distribution-stats`, `jobs`, `pay`, `refund`, `refund-sweep`, `reject`, `results`, `service`, `stats`, `status`, `submit` |
| `analytics` | Chain analytics and monitoring commands | `alerts`, `dashboard`, `monitor`, `optimize`, `predict`, `summary` |
| `blockchain` | Multi-chain management commands | `add`, `backup`, `block`, `consensus`, `create`, `delete`, `height`, `info`, `instances`, `list`, `migrate`, `monitor`, `remove`, `restore`, `start`, `status`, `stop`, `sync-status` |
| `bond` | Provider performance bond lifecycle commands. | `appeal`, `challenge`, `create`, `lock`, `lock-onchain`, `release`, `resolve-appeal`, `slash`, `status`, `suspend`, `top-up` |
| `bootstrap` | Bootstrap local development and configuration files. | `bootstrap-env` |
| `brand` | Show and manage white-label brand settings. | `list`, `show` |
| `bridge` | Cross-chain bridge management | `attest`, `balance`, `confirm`, `deposits`, `health`, `ingest-header`, `ledger`, `lock`, `oracle-status`, `pending`, `proof`, `register-validator`, `security-status`, `sign-proof`, `start`, `status`, `stop`, `store-header`, `unlock`, `validators` |
| `cluster` | Cluster management and operations | `balance`, `status`, `sync` |
| `coin-requests` | Manage coin transfer requests. | `approve`, `execute`, `list`, `reconcile`, `reject`, `reopen`, `request`, `show` |
| `compliance` | Compliance policy, classification, and audit commands. | `check`, `classify`, `export-audit` |
| `config` | Manage CLI configuration | `check`, `check-keys`, `edit`, `environments`, `export`, `get`, `get-secret`, `import-config`, `path`, `profiles`, `reset`, `set`, `set-secret`, `show`, `unset`, `validate` |
| `contract` | Smart contract operations | `call`, `deploy`, `list`, `messaging-messages`, `messaging-reputation`, `messaging-search`, `messaging-state`, `messaging-topics`, `verify` |
| `crosschain` | Cross-chain trading operations | `bridge`, `bridge-status`, `confirm`, `pools`, `rates`, `stats`, `status`, `swap`, `swaps` |
| `dashboard` | Operational dashboards for customers and shops. | `customer`, `shop` |
| `deploy` | Deploy and manage white-label platform configurations. | `deploy-brand` |
| `developer` | Developer registry commands. | `list`, `register` |
| `dispute` | File, inspect and rule on disputes: evidence, arbitrator votes, and payment rulings. | `active`, `arbitrator`, `auto-adjudicate`, `evidence`, `file`, `get`, `resolve`, `rule-escalated`, `user`, `vote`, `votes` |
| `economics` | Economic intelligence, modeling, and OpenClaw DAO governance. | `distributed`, `market`, `model`, `propose`, `status`, `vote` |
| `edge` | Edge API commands for island, GPU, database, serve, and metrics operations | `balance`, `database`, `gpu`, `island`, `metrics`, `serve`, `status`, `transfer` |
| `exchange` | Exchange integration and trading management commands | `add-liquidity`, `create-pair`, `list`, `monitor`, `node`, `order`, `prepay`, `register`, `sell_admin`, `start-trading`, `status`, `trades`, `verify` |
| `exchange-island` | Exchange commands for trading AIT against ETH on the island | `buy`, `cancel`, `orderbook`, `orders`, `rates`, `sell` |
| `energy` | Energy-floor pricing, operator signing, and provider tariff management | `floor`, `operator`, `provider`, `suggest` |
| `explorer` | Blockchain Explorer commands - access blockchain data via Explorer API | `activity-timeline`, `block`, `block-by-hash`, `blocks-by-address`, `chain-head`, `chains`, `latest-blocks`, `network-stats`, `non-empty-blocks`, `provider-reputation`, `search-transactions`, `top-addresses`, `transaction`, `transaction-by-hash` |
| `genesis` | Genesis block and wallet generation commands | `info`, `init`, `reset`, `sync-from-hub`, `verify` |
| `governance` | Governance operations — on-chain proposals, voting, and execution | `aggregate-votes`, `close`, `execute`, `execute-cross-chain`, `get`, `list`, `profile`, `propagate`, `proposal`, `propose`, `stake`, `status`, `unstake`, `vote`, `voting-power` |
| `gpu` | Local GPU service commands for hardware management | `discover`, `list-gpus`, `register`, `unregister`, `update` |
| `gpu-onchain` | GPU resource tracking commands (on-chain) | `allocate`, `allocations`, `deregister`, `list`, `query`, `register`, `release` |
| `grant` | DAO grant proposal commands. | `approve-milestone`, `create`, `disburse`, `list`, `milestone`, `process`, `vote` |
| `health` | Probe remote AITBC service health endpoints. |  |
| `ipfs` | Local content-addressed storage (IPFS-compatible surface). | `download`, `island`, `list`, `pin`, `unpin`, `upload` |
| `list` | Legacy wallet list alias |  |
| `market` | GPU and software offers published by shop miners | `admin`, `cancel`, `download`, `escrow`, `exchange`, `gpu`, `hermes`, `host`, `hosting-status`, `job-probe`, `jobs`, `list`, `match`, `offer`, `offer-cancel`, `offer-disable`, `offer-list`, `payment`, `process`, `provider-pin`, `providers`, `rate`, `ratings`, `run`, `status`, `sync-ratings`, `transcribe` |
| `messaging` | On-chain forum messaging (signed MESSAGE txs) | `dm`, `hide`, `list`, `lock`, `mod-grant`, `mod-revoke`, `moderators`, `pin`, `reputation`, `send`, `show`, `state`, `stats`, `subscribe`, `topic`, `topics`, `unhide`, `unlock`, `unpin`, `vote` |
| `mining` | Mining operations commands | `list`, `start`, `status`, `stop` |
| `monitor` | Monitoring, metrics, and alerting commands | `alerts`, `campaign-stats`, `campaigns`, `dashboard`, `history`, `metrics`, `sweepers`, `webhooks` |
| `network` | Peer connectivity and network operations | `force-sync`, `gossip`, `heartbeat`, `lease-status`, `peers`, `set-sync-source`, `status`, `subscribe`, `subscribers`, `test` |
| `node` | Node management commands | `add`, `bridge`, `chain`, `chains`, `hub`, `info`, `island`, `list`, `mempool`, `monitor`, `node-info`, `remove`, `test` |
| `operations` | **Legacy** on-chain operations commands. Hidden from `aitbc --help`; prefer the top-level `aitbc ai`, `aitbc agent`, `aitbc governance`, and `aitbc market` groups. | `agent`, `governance` |
| `oracle` | Local data oracle for agent data availability announcements. | `listings`, `store` |
| `performance` | Performance monitoring and optimization | `benchmark`, `optimize`, `tune` |
| `platform` | Scaffold white-label platform configurations. | `init-platform` |
| `plugin` | Scaffold and manage AITBC plugins. | `create`, `list`, `load` |
| `pool-hub` | Pool hub management for SLA monitoring and billing | `sla`, `status` |
| `prometheus` | Query Prometheus and inspect scrape targets, rules, and alerts. | `alert-history`, `alerts`, `check`, `metric`, `query`, `rules`, `series`, `targets` |
| `reinvest` | Autonomous reinvestment and capacity planning commands. | `policy`, `simulate` |
| `reputation` | Reputation management commands | `create-profile`, `feedback`, `leaderboard`, `metrics`, `profile`, `trust-score` |
| `resource` | Manage agent resource allocations via coordinator-api | `allocate`, `deallocate`, `optimize`, `status` |
| `restart` | Restart all AITBC services for the current (or selected) role |  |
| `script` | Script execution and management | `list`, `run` |
| `security` | Security audit and monitoring | `audit`, `patch`, `scan` |
| `simulate` | Simulate blockchain scenarios and test environments | `ai-jobs`, `blockchain`, `network`, `price`, `result`, `run`, `status`, `wallets` |
| `start` | Start all AITBC services for the current (or selected) role |  |
| `stop` | Stop all AITBC services for the current (or selected) role |  |
| `sync` | Blockchain synchronization utilities | `bulk`, `status` |
| `system` | System management commands | `architect`, `audit`, `cat`, `check`, `config`, `cron`, `env-names`, `env-set`, `file`, `file-info`, `logs`, `restart`, `run-script`, `show`, `start`, `status`, `stop` |
| `trade` | Inter-chain trading operations | `chains`, `create`, `discover`, `get`, `health`, `history`, `list`, `lock-escrow`, `match`, `match-all`, `refund`, `register-chain`, `search`, `settle`, `settlement-status`, `status`, `subscription-status`, `sync`, `sync-status`, `watch` |
| `transactions` | Transaction management commands | `batch`, `estimate-fee`, `pending`, `search`, `send`, `status` |
| `update` | Pull the latest code and run scripts/deployment/update.sh. |  |
| `version` | Show version information |  |
| `wallet` | Manage your wallets and transactions | `address`, `backup`, `balance`, `bridge`, `create`, `delete`, `earn`, `eth-balance`, `eth-send`, `export`, `import-wallet`, `info`, `inspect`, `liquidity-claim`, `liquidity-stake`, `liquidity-unstake`, `list`, `multisig-create`, `multisig-propose`, `multisig-sign`, `request-payment`, `restore`, `rewards`, `send`, `spend`, `stake`, `staking-info`, `stats`, `switch`, `transactions`, `unstake` |
| `workflow` | Workflow management commands | `create`, `list`, `run`, `status`, `stop` |
| `zk` | Zero-knowledge proof commands. | `circuits`, `health`, `verify` |
| `http` | Generic HTTP client for local AITBC services | `call` |
| `service` | Manage AITBC systemd services | `harden` |
| `liquidity-stake` | Stake tokens into an on-chain liquidity pool to earn rewards |  |
| `stake` | Stake AITBC tokens on-chain for a configurable lock duration |  |
| `unstake` | Unstake tokens once the lock period ends and withdraw the principal |  |
| `eth` | Inspect public Sepolia ETH activity — read-only, key-free, no polling | `transfers` |
| `agent-staking` | Manage agent-economy stakes (operator-signed /rpc/agent-staking routes) | `add`, `claim`, `complete`, `distribute`, `performance`, `stake`, `status`, `unbond` |
| `bounty` | Manage bounty locks and submissions (operator-signed /rpc/bounty routes) | `deploy`, `dispute`, `expire`, `resolve`, `status`, `submit`, `verify` |
| `liquidity` | Build unsigned LIQUIDITY_* transactions via the node's build routes | `build-claim`, `build-deposit`, `build-withdraw`, `stakes` |

## Market

`aitbc market` is the canonical group for GPU and software offers published by shop miners (Ollama, Whisper, FFmpeg, Hermes Agent). These are local/shop offers matched by the coordinator and executed on a provider's GPU.

Use `aitbc market` for AI jobs and local GPU offers.
