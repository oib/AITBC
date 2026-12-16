# Exchange CLI Options

**Level**: Advanced
**Prerequisites**: Scenario 62 Interchain Trade
**Estimated Time**: 20 minutes
**Last Updated**: 2026-11-21
**Version**: 1.0

**Legs**: 6

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Exchange CLI Options

---

## Scenario Overview

> **Option-coverage scenario (EXCHANGE-OPTS-1).** This play walks the
> previously unexercised `aitbc exchange` + `aitbc exchange-island`
> options — the local-file integration commands, the hub-exchange
> signed-envelope family, the prepaid-ETH lane, the read-only verifier,
> and the exchange-island buy/sell wallet flag.
>
> Played on node0 against the live hub exchange at
> `https://hub.example.net` (the exchange service itself is
> loopback-bound on hub; nginx serves the public `/api/exchange/*`
> reads). **Sandbox substitution:** on the A2 test mesh use the hub's own
> origin (e.g. `http://10.103.5.113`) — the sandbox path layout differs,
> so the hub-exchange `node list` / `market stats` reads can return
> "Not found" there; the local-file and refusal legs are unaffected.
> `exchange monitor --real-time` never exits by design — scripted replays
> need `timeout` (see Step 1). Every signed or money-moving command stops at a free refusal —
> a nonexistent `--wallet nosuch-exchopts1`, a positivity guard, a
> per-call cap, or a missing island-credentials file. Nothing is signed
> by a real wallet, nothing is spent, no exchange order or chain
> transaction is created.
>
> The `aitbc exchange` integration commands (`register`, `create-pair`,
> `start-trading`, `add-liquidity`, `monitor`) read and write only the
> local file `~/.aitbc/exchanges.json` — they touch neither the chain
> nor any service. They are played under a throwaway
> `HOME=/tmp/exchopts1-home` so the only "record" created is a scratch
> file that is deleted at the end of the step.

### What You'll Learn

- Which `aitbc exchange` commands are local-file only (no network)
- How the signed hub-exchange family refuses on an unknown wallet
  before any signature or HTTP POST
- How `prepay deposit`'s `--max-eth` cap refuses before the wallet is
  even resolved
- That `order book` is a public read on the hub — the canonical
  `/api/orders/orderbook` path 401s through nginx's generic `/api/`
  mount, and the CLI falls back to the public `/exchange-api/orderbook`
  alias (#3967) — while `node list`, `order my`, and `sell_admin
  status` are public reads too
- The verifier's missing-table guard: `exchange verify --rpc-url` on a
  DB without the exchange schema reports FAIL rows, not a traceback
  (the original play's drift is fixed)

---

## Prerequisites

- AITBC CLI (`aitbc`) installed and on `$PATH`
- For the live reads: the hub exchange reachable at
  `https://hub.example.net`
- No wallet named `nosuch-exchopts1` (the refusing argument)

---

## Steps

### Step 1: Local-file exchange integrations (scratch HOME)

`register`, `create-pair`, `start-trading`, `add-liquidity` and
`monitor` operate solely on `~/.aitbc/exchanges.json`. Point `HOME` at
a scratch directory so the file written is throwaway:

```bash
export HOME=/tmp/exchopts1-home && mkdir -p $HOME
aitbc exchange register --name fixturex --api-key nosuch-key --sandbox --description "EXCHANGE-OPTS-1 scratch fixture"
```

**Expected output (exit 0):**

```
Exchange 'fixturex' registered successfully
+------------+----------------------------------+
| Field      | Value                            |
+============+==================================+
| exchange   | fixturex                         |
+------------+----------------------------------+
| status     | registered                       |
+------------+----------------------------------+
| sandbox    | True                             |
+------------+----------------------------------+
| created_at | <timestamp>                      |
+------------+----------------------------------+
```

```bash
aitbc exchange create-pair --base-asset AIT --quote-asset ETH --exchange fixturex --min-order-size 0.5 --price-precision 3 --quantity-precision 2
```

**Expected output (exit 0):** `Trading pair 'AIT/ETH' created on
fixturex` plus a table echoing `min_order_size 0.5`,
`price_precision 3`, `quantity_precision 2`.

```bash
aitbc exchange start-trading --pair AIT/ETH --price 0.0001 --base-liquidity 5000 --quote-liquidity 0.5 --exchange fixturex
```

**Expected output (exit 0):** `Trading started for pair 'AIT/ETH' on
fixturex` plus `status trading_active`, `initial_price 0.0001`.

```bash
aitbc exchange add-liquidity --pair AIT/ETH --amount 100 --side buy --exchange fixturex
```

**Expected output (exit 0):** `Added liquidity to AIT/ETH on fixturex
(buy side): 100 ETH` — the buy side adds to `quote_liquidity`
(`0.5` → `100.5`), and since the pair is `BASE/QUOTE` = `AIT/ETH` the
amount is denominated in the quote asset (ETH). `--side sell` would add
base-asset (AIT) units to `base_liquidity`; `--side both` adds the
amount to each side in that side's own units (#2447).

```bash
aitbc exchange monitor --real-time --interval 30
```

**Expected output (exit 0, runs until Ctrl-C):** a JSON document with
`"monitoring_active": true`, `"real_time": true`, `"interval": 30`
and the pair listed `status: active`, followed by the warning line
`Real-time monitoring enabled. Re-scanning every 30 seconds (Ctrl-C to
stop).` (#2447 — the flag now actually loops: the exchanges file is
re-read and the snapshot re-printed every interval). For a scripted
replay, run it under `timeout 35` and expect at least two snapshots.

```bash
aitbc exchange monitor --pair AIT/ETH --exchange fixturex --interval 15
```

**Expected output (exit 0):** same JSON shape, `"real_time": false`,
`"interval": 15` — `--exchange` filters to the named integration.

Clean up the scratch home afterwards:

```bash
rm -rf /tmp/exchopts1-home
```

### Step 2: Hub-exchange reads (live, public)

The hub's nginx serves the exchange's public GETs. `node list` is the
participants board — six island nodes are `seeded`; `node0` registered
itself on 2026-11-19 (#2447):

```bash
aitbc exchange node list --exchange-url https://hub.example.net
```

**Expected output (exit 0):** JSON `{"nodes": [...]}` — seven rows
(`bridge`, `bridge-old`, `hub`, `hub1`, `node0`, `node1`, `node2`):
`node0` reads `"status": "registered"` with a `registered_at` timestamp;
the other six are `"status": "seeded"`, `"registered_at": null`.

`order my` needs no wallet when a plain `--address` is passed — an
address with no registry row reads back unregistered:

```bash
aitbc exchange order my --address 0x0000000000000000000000000000000000000001 --exchange-url https://hub.example.net
```

**Expected output (exit 0):**

```
My exchange orders
==================
{
  "address": "0x0000000000000000000000000000000000000001",
  "label": null,
  "registered": false,
  "next_nonce": 0,
  "orders": []
}
```

`order book` is a public read like the rest of the step. On the hub the
canonical `GET /api/orders/orderbook` falls into nginx's generic `/api/`
mount → api-gateway → 401, and the CLI transparently retries the public
alias `GET /exchange-api/orderbook` which proxies the exchange service
directly (#3967) — so the flag exercises the fallback path and still
answers the book:

```bash
aitbc exchange order book --exchange-url https://hub.example.net
```

**Expected output (exit 0):** the order-book JSON — `"buys"` and
`"sells"` ladders (up to 20 rows each, fields `id`, `order_type`,
`amount`, `price`, `total`, `filled`, `remaining`, `status`,
`created_at`, `node`, `expiry_height`, `funded_state`, `out_of_band`)
plus `"levels"` per-price depth sums and, when the hub has a band
configured, `"price_band"`.

`sell_admin status` reads the sell-lane config on the hub's bridge
mount — public, live, and free:

```bash
aitbc exchange sell_admin status --hub-url https://hub.example.net
```

**Expected output (exit 0):** JSON with `"enabled": true`, `chain_id
bc-2`, the escrow/treasury addresses, and the non-secret limits
(`max_eth_per_tx`, `sell_daily_cap` fields, `escrow_wallet_configured`).
A dead URL exercises the flag's error path instead:

```bash
aitbc exchange sell_admin status --hub-url http://127.0.0.1:9
```

**Expected output (exit 1):** `Failed to read sell config status: GET
request failed: … Connection refused`.

### Step 3: Signed hub-exchange commands (free refusals)

Every command in this family resolves the signer wallet **before** it
signs or POSTs, so a nonexistent wallet name is a free refusal that
never reaches the exchange. node0 also has no file wallets, so the
abort is deterministic.

`order place` checks positivity first — an `--amount 0` stops even
earlier:

```bash
aitbc exchange order place --side BUY --amount 0 --price 0.0001 --wallet nosuch-exchopts1
```

**Expected output (exit 4):** `amount and price must be positive`

```bash
aitbc exchange order place --side BUY --amount 1 --price 0.0001 --expires-in 720 --chain-id nosuch-chain --exchange-url http://127.0.0.1:9 --wallet nosuch-exchopts1
```

**Expected output (exit 2):** wallet-not-found is `NotFoundError` — a
missing resource, same code as bridge `status`/`proof` on a missing
transfer (#2438/#2450):

```
Failed to get wallet info: GET request failed: 404 Client Error: Not Found for url: http://localhost:8108/v1/wallets/nosuch-exchopts1
Wallet 'nosuch-exchopts1' not found as a file wallet.
  searched: /root/.aitbc/wallets, /var/lib/aitbc/wallets
  pass --wallet-path <file> to point at it directly
```

The same wallet gate covers `order cancel`, `node register`, and
`node set-payout` — the envelope is never built, so `--expires-in`,
`--chain-id`, `--label`, and the bogus `--exchange-url` are parsed but
no signature or request is produced:

```bash
aitbc exchange order cancel 1 --expires-in 60 --wallet nosuch-exchopts1 --chain-id nosuch-chain --exchange-url http://127.0.0.1:9
```

**Expected output (exit 2):** the same wallet-not-found abort.

```bash
aitbc exchange node register --wallet nosuch-exchopts1 --label nosuch-label --chain-id nosuch-chain --exchange-url http://127.0.0.1:9
```

**Expected output (exit 2):** the same wallet-not-found abort.

```bash
aitbc exchange node set-payout --eth-address 0x0000000000000000000000000000000000000001 --wallet nosuch-exchopts1 --chain-id nosuch-chain --exchange-url http://127.0.0.1:9
```

**Expected output (exit 2):** the same wallet-not-found abort (the
`--eth-address` normalises to EIP-55 before the wallet is touched, so
a malformed address refuses even earlier with `Invalid --eth-address`).

`order fund` resolves the wallet address without key material (the
`--print` path never signs) — an unknown name still refuses:

```bash
aitbc exchange order fund 999999 --fee 0.01 --print --wallet nosuch-exchopts1 --rpc-url http://127.0.0.1:9 --exchange-url http://127.0.0.1:9
```

**Expected output (exit 2):**

```
Failed to get wallet info: GET request failed: 404 Client Error: Not Found for url: http://localhost:8108/v1/wallets/nosuch-exchopts1
Wallet 'nosuch-exchopts1' not found
```

### Step 4: Prepaid-ETH lane (free refusals)

`prepay deposit` enforces its per-call cap before the wallet is
resolved — `--amount-eth` above `--max-eth` is the cheapest refusal:

```bash
aitbc exchange prepay deposit --amount-eth 0.05 --max-eth 0.01 --wallet nosuch-exchopts1 --exchange-url http://127.0.0.1:9 --eth-rpc-url http://127.0.0.1:9
```

**Expected output (exit 1):** `--amount-eth 0.05 exceeds the per-call
cap 0.01 ETH — pass --max-eth to raise it`

Inside the cap, the wallet gate fires next:

```bash
aitbc exchange prepay deposit --amount-eth 0.005 --max-eth 0.01 --wallet nosuch-exchopts1 --exchange-url http://127.0.0.1:9 --eth-rpc-url http://127.0.0.1:9
```

**Expected output (exit 2):**

```
Failed to get wallet info: GET request failed: 404 Client Error: Not Found for url: http://localhost:8108/v1/wallets/nosuch-exchopts1
Wallet 'nosuch-exchopts1' not found
```

Default mode is `--print` (unsigned preview) — even with a real wallet
nothing broadcasts without `--send`; the play stops at the wallet gate
because a successful preview would still read the participants board
and resolve the deposit address.

### Step 5: Exchange verifier (read-only)

`exchange verify` runs `scripts/exchange/exchange_verify.py` read-only
(SQLite `mode=ro`). Its `--db`/`--bridge-db` path guard demands an
existing regular file under `/var/lib/aitbc/`:

```bash
aitbc exchange verify --db /tmp/nosuch.db
```

**Expected output (exit 1):**
`Error: --db: cannot read /tmp/nosuch.db: [Errno 2] No such file or directory: '/tmp/nosuch.db'`

node0 carries no exchange DB; pointing `--db` at the node's real
`bridge_deposits.db` exercises the verifier on a file that opens but
lacks the exchange schema — reported cleanly in `--json`:

```bash
aitbc exchange verify --db /var/lib/aitbc/data/bridge_deposits.db --json
```

**Expected output (exit 1):**

```json
{
  "ok": false,
  "fail": 1,
  "warn": 0,
  "findings": [
    {
      "severity": "FAIL",
      "scope": "db",
      "message": "phase-3 columns absent — is this a pre-settlement exchange DB? (no such table: orders)"
    }
  ]
}
```

The text renderer reports the same finding:

```bash
aitbc exchange verify --db /var/lib/aitbc/data/bridge_deposits.db --settlement
```

**Expected output (exit 1):**

```
FAIL db: phase-3 columns absent — is this a pre-settlement exchange DB? (no such table: orders)
FAIL — 1 failures, 0 warnings
```

> **Resolved (21 Nov sweep):** the drift flagged during the original
> play is fixed — `scripts/exchange/exchange_verify.py` now guards the
> eth-chain and ait-chain legs with `sqlite3.OperationalError` catches,
> so a DB without the exchange schema reports FAIL rows instead of an
> unhandled traceback:

```bash
aitbc exchange verify --db /var/lib/aitbc/data/bridge_deposits.db --bridge-db /var/lib/aitbc/data/bridge_deposits.db --rpc-url http://127.0.0.1:9 --ait-rpc http://127.0.0.1:9 --escrow-address 0x40c7181b639A2642294A802b1CD60C7a0d531a07 --bridge-address 0x0000000000000000000000000000000000000001 --settlement --json
```

**Expected output (exit 1):** `"ok": false` JSON with `FAIL`-severity
`db` findings of the form `phase-3 columns absent — is this a
pre-settlement exchange DB? (no such table: trades)` / `(no such table:
orders)` — one per leg that hits a missing table. No traceback; every
flag in the argv is still exercised end-to-end into the script.

### Step 6: exchange-island buy/sell (free refusals)

The island exchange commands load island credentials before the wallet
is touched — but node0 and node1 now **have**
`/var/lib/aitbc/island_credentials.json` (created during the round-5
island work), so the credentials refusal is unreachable there and the
wallet gate fires next: `--wallet` is exercised as a parse-time flag
inside a refusal that never signs. A non-positive amount refuses even
earlier:

```bash
aitbc exchange-island buy --ait-amount 0 --quote-currency ETH --wallet nosuch-exchopts1
```

**Expected output (exit 4):**

```
AIT amount must be greater than 0
Error creating buy order: AIT amount must be greater than 0
```

```bash
aitbc exchange-island buy --ait-amount 1 --quote-currency ETH --wallet nosuch-exchopts1
```

**Expected output (exit 2):** island credentials load, then the wallet
lookup refuses — `NotFoundError`, the same exit-2 class as every
wallet-not-found gate (#4773): preceded by `Failed to get wallet info: …
404 /v1/wallets/nosuch-exchopts1` daemon noise (same class as S75/S78):

```
Wallet 'nosuch-exchopts1' not found as a file wallet.
  searched: /root/.aitbc/wallets, /var/lib/aitbc/wallets
  pass --wallet-path <file> to point at it directly
Error creating buy order: Wallet 'nosuch-exchopts1' not found as a file wallet.
```

```bash
aitbc exchange-island sell --ait-amount 1 --quote-currency ETH --wallet nosuch-exchopts1
```

**Expected output (exit 2):** the same wallet refusal with
`Error creating sell order:` as the last line.

> On a node **without** island credentials the order flips: the
> credentials check runs first and the refusal is
> `Island credentials not found: … Run 'aitbc node island join' to join
> an island first` (exit 2 — `abort()` categorises "not found" to
> `NotFoundError`) — the wallet flag is still parsed but never
> resolved. Under `--output json` the wallet refusal prints two JSON
> error objects back to back (inner wallet error + outer command
> error) — a known double-document wart, not valid single-document
> JSON.

---

## Option coverage result

49 previously-unexercised non-secret options exercised across the two
census groups (all outputs verified live on node0, `logger -t coderA`):

| Option | Command | Play | Exit class |
|---|---|---|---|
| `--exchange` | `exchange add-liquidity` | scratch-HOME live | ok (0) |
| `--min-order-size` | `exchange create-pair` | scratch-HOME live | ok (0) |
| `--price-precision` | `exchange create-pair` | scratch-HOME live | ok (0) |
| `--quantity-precision` | `exchange create-pair` | scratch-HOME live | ok (0) |
| `--real-time` | `exchange monitor` | scratch-HOME live | ok (0) |
| `--interval` | `exchange monitor` | scratch-HOME live | ok (0) |
| `--exchange-url` | `exchange node list` | live hub read | ok (0) |
| `--label` | `exchange node register` | wallet-gate refusal | expected-refusal (2) |
| `--chain-id` | `exchange node register` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange node register` | wallet-gate refusal | expected-refusal (2) |
| `--wallet` | `exchange node set-payout` | wallet-gate refusal | expected-refusal (2) |
| `--chain-id` | `exchange node set-payout` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange node set-payout` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange order book` | live public read (canonical 401 → `/exchange-api/` alias fallback, #3967) | ok (0) |
| `--expires-in` | `exchange order cancel` | wallet-gate refusal | expected-refusal (2) |
| `--wallet` | `exchange order cancel` | wallet-gate refusal | expected-refusal (2) |
| `--chain-id` | `exchange order cancel` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange order cancel` | wallet-gate refusal | expected-refusal (2) |
| `--fee` | `exchange order fund` | wallet-gate refusal | expected-refusal (2) |
| `--print` | `exchange order fund` | wallet-gate refusal | expected-refusal (2) |
| `--wallet` | `exchange order fund` | wallet-gate refusal | expected-refusal (2) |
| `--rpc-url` | `exchange order fund` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange order fund` | wallet-gate refusal | expected-refusal (2) |
| `--address` | `exchange order my` | live hub read | ok (0) |
| `--exchange-url` | `exchange order my` | live hub read | ok (0) |
| `--expires-in` | `exchange order place` | wallet-gate refusal | expected-refusal (2) |
| `--chain-id` | `exchange order place` | wallet-gate refusal | expected-refusal (2) |
| `--exchange-url` | `exchange order place` | wallet-gate refusal | expected-refusal (2) |
| `--wallet` | `exchange prepay deposit` | wallet-gate refusal | expected-refusal (2) |
| `--max-eth` | `exchange prepay deposit` | cap refusal | expected-refusal (1) |
| `--exchange-url` | `exchange prepay deposit` | cap/wallet refusal | expected-refusal (1/2) |
| `--eth-rpc-url` | `exchange prepay deposit` | cap/wallet refusal | expected-refusal (1/2) |
| `--sandbox` | `exchange register` | scratch-HOME live | ok (0) |
| `--description` | `exchange register` | scratch-HOME live | ok (0) |
| `--hub-url` | `exchange sell_admin status` | live hub read + conn-refused | ok (0) / expected-refusal (1) |
| `--price` | `exchange start-trading` | scratch-HOME live | ok (0) |
| `--base-liquidity` | `exchange start-trading` | scratch-HOME live | ok (0) |
| `--quote-liquidity` | `exchange start-trading` | scratch-HOME live | ok (0) |
| `--exchange` | `exchange start-trading` | scratch-HOME live | ok (0) |
| `--db` | `exchange verify` | path-guard + live FAIL row | expected-refusal (1) |
| `--bridge-db` | `exchange verify` | live FAIL rows | expected-refusal (1) |
| `--rpc-url` | `exchange verify` | live FAIL rows | expected-refusal (1) |
| `--ait-rpc` | `exchange verify` | live FAIL rows | expected-refusal (1) |
| `--escrow-address` | `exchange verify` | live FAIL rows | expected-refusal (1) |
| `--bridge-address` | `exchange verify` | live FAIL rows | expected-refusal (1) |
| `--settlement` | `exchange verify` | live FAIL row | expected-refusal (1) |
| `--json` | `exchange verify` | live FAIL row | expected-refusal (1) |
| `--wallet` | `exchange-island buy` | wallet-not-found (island creds now present on node0/node1) | expected-refusal (2) |
| `--wallet` | `exchange-island sell` | wallet-not-found (island creds now present on node0/node1) | expected-refusal (2) |

Exit classes: ok exit 0 (14 plays — `order book` joined the public
reads via the `/exchange-api/` alias fallback, #3967), expected-refusal
exit 1/2/4 (11 plays — wallet-not-found gates are `NotFoundError`/2,
input-validation refusals stay 4; the former `exchange_verify.py`
`no such table: trades` traceback now reports FAIL rows; drift fixed).

---

## Safety notes

- `exchange order place/cancel/fund`, `node register/set-payout` all
  sign an envelope with the node's wallet — never run them with a real
  wallet unless an order/registration is intended; the signatures are
  dedupe keys on the hub.
- `exchange prepay deposit --send` broadcasts a real Sepolia ETH
  transaction; the default `--print` preview still requires a
  registered-node row to succeed.
- The `exchange register/create-pair/start-trading/add-liquidity`
  family silently writes `~/.aitbc/exchanges.json` in the caller's
  HOME — on a node with a real integration file, a scratch `HOME` is
  the safe sandbox.
