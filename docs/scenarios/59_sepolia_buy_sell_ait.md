# Sepolia Buy/Sell AIT via the ETH Bridge

**Level**: Operator
**Prerequisites**: per-node Sepolia wallets (`aitbc-ops:docs/ops/node-sepolia-wallets.md`)
(ETH-1) — a funded `sepolia` wallet file on node0 and/or node2
**Estimated Time**: 15 minutes per direction, mostly waiting for confirmations
**Last Updated**: 2026-11-21
**Version**: 1.0

**Legs**: 15 (A×3 buy, B×3 sell, C×2 escrowed sell, D×2 signed orders, E×5 funded orders)

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

breadcrumb: Home > Scenarios > Sepolia Buy/Sell AIT via the ETH Bridge

---

## Scenario Overview

> **Operator play:** both directions move real (testnet) value and burn or
> mint AIT. Every send step is an operator action; nothing here runs
> automatically.

Two plays against the live Sepolia bridge (bridge wallet
`0x310dcE00270D0aC10CAccfBD636Ff07BD5648781`, ≈0.064 ETH float and
nonce 12 — point-in-time figures from the 21 Nov check; re-verify live):

- **Scenario A — buy AIT**: node0's Sepolia wallet sends ETH to the bridge
  wallet; the bridge monitor detects it, prices it, and pays out AIT from
  the hub payout wallet to the depositor's AIT address.
- **Scenario B — sell AIT**: node2 burns AIT via a signed
  `BRIDGE_WITHDRAW`; hub's withdrawal monitor sees the sealed burn and
  releases ETH from the bridge wallet to node2's Sepolia address.

### Safe test amounts (chosen for the ≈0.064 ETH float, 21 Nov)

| play | amount | why |
|---|---|---|
| A — deposit | **0.002 ETH** | 2× `MIN_ETH_DEPOSIT` (0.001); ≈$5 ⇒ ~18 AIT payout at current oracle prices (ETH ≈$2,508, AIT ≈$0.279 — point-in-time, 13 Oct) — far under `BRIDGE_MAX_PAYOUT_FRACTION` (0.5 × payout-wallet float; ~747 AIT at the 13 Oct check, re-verify live); deposits *grow* the ETH float |
| B — withdraw | **10 AIT** | far above `MIN_AIT_WITHDRAW` (0.01); ≈$2.79 ⇒ ~0.0011 ETH released + ~0.0002 gas — ~2% of the 0.064 ETH float; stays well above the 0.005 ETH `ETH_WITHDRAW_MIN_RESERVE` |

### Use Case

Proves the bridge works end-to-end in both directions on the per-node
wallets created by ETH-1, without touching the bridge wallet key.

---

## Scenario A — buy AIT (node0)

### Step A1 — preflight on any host (read-only)

```bash
# instructions + estimate, served by the wallet daemon. node0's own
# wallet service is bridge-configured since the 21 Nov fix (Gap 1) —
# it answers POST /v1/bridge/deposit directly; hub's daemon stays
# loopback-only (127.0.0.1:8108).
ssh node0 'curl -s -X POST http://localhost:8108/v1/bridge/deposit \
  -H "Content-Type: application/json" \
  -d "{\"eth_amount\": \"0.002\", \"ait_address\": \"<node0-sepolia-address>\"}"'
```

Expect `"status": "ready"`, `instructions.send_eth_to` =
`0x310dcE00270D0aC10CAccfBD636Ff07BD5648781`, and
`instructions.transaction_data_hex` = the `0x`-prefixed hex of the UTF-8
recipient string (see "data format" below).

Equivalent MCP call (read-only):
`get_eth_bridge_deposit_instructions(eth_amount=0.002, ait_address=..., role="hub")`.

### Step A2 — the deposit send (operator, on node0)

`aitbc wallet bridge deposit` calls `wallet_daemon_url` for the
instructions. Since the 21 Nov fix (Gap 1) node0's own wallet service is
bridge-configured and answers `POST /v1/bridge/deposit`, so the CLI path
below runs directly on node0 — `wallet bridge deposit` was used live
this way. (Hub's daemon remains loopback-only `127.0.0.1:8108`.)

**Option A2.1 — `wallet bridge deposit` on node0 (the live path)**

node0's `/etc/aitbc/exchange.env` already carries the bridge config
(lines shown for reference / for reproducing on another node — check
before appending duplicates):

```bash
# on node0, as root — the lines now present in /etc/aitbc/exchange.env
# (comment on its own line; EnvironmentFile does not strip inline
# comments). Shown for reference — already applied, do not duplicate:
cat >> /etc/aitbc/exchange.env <<'EOF'
ETH_WALLET_ADDRESS=0x310dcE00270D0aC10CAccfBD636Ff07BD5648781
ETH_NETWORK=sepolia
ETH_RPC_URL=https://ethereum-sepolia-rpc.publicnode.com
EOF
systemctl restart aitbc-wallet && systemctl is-active aitbc-wallet

cd /opt/aitbc
venv/bin/python -m aitbc_cli wallet bridge deposit \
  --wallet-name sepolia --amount 0.002 \
  --eth-rpc-url https://ethereum-sepolia-rpc.publicnode.com \
  --confirm
# wallet password prompt (TTY) — the CLI signs the ETH tx with the
# sepolia key; the AIT recipient is that same 0x address.
# Without --confirm the command is a dry run: it prints the plan and
# moves nothing (#4391).

# installed entry-point equivalent (aitbc on PATH):
aitbc wallet bridge deposit --wallet-name sepolia --amount 0.002 \
  --eth-rpc-url https://ethereum-sepolia-rpc.publicnode.com \
  --confirm
```

**Non-interactive form (agents / no TTY):** the same command takes
`--password-file` or `--password-stdin` like every signing command. The
shared order is `--password-stdin` → `--password-file` → `--password`
(deprecated) → `AITBC_WALLET_PASSWORD_FILE` → `AITBC_WALLET_PASSWORD[_<NAME>]`
→ keyring → TTY prompt; an explicit flag always beats env and keyring.
Keep the password file **on the node that owns the wallet** (here: node0),
mode `0600`, owned by the user that runs the CLI — never in the repo,
never copied to another node:

```bash
# file form — /etc/aitbc/sepolia.wallet.pass must be 0600 on node0:
venv/bin/python -m aitbc_cli wallet bridge deposit \
  --wallet-name sepolia --amount 0.002 \
  --eth-rpc-url https://ethereum-sepolia-rpc.publicnode.com \
  --password-file /etc/aitbc/sepolia.wallet.pass \
  --confirm

# stdin form — the secret never touches argv or a file:
ssh node0 'read -rs PASS'   # or deliver it from your secrets store
printf '%s\n' "$PASS" | ssh node0 'cd /opt/aitbc && \
  venv/bin/python -m aitbc_cli wallet bridge deposit \
  --wallet-name sepolia --amount 0.002 \
  --eth-rpc-url https://ethereum-sepolia-rpc.publicnode.com \
  --password-stdin --confirm'
```

**Option A2.2 — manual send (no CLI)**

Still needed when the AIT recipient differs from the sender's wallet —
the CLI hard-binds recipient = signing wallet (Gap 2). Send the Sepolia
tx from the `sepolia` key with any ETH tooling:
`to = 0x310dcE00270D0aC10CAccfBD636Ff07BD5648781`, `value = 0.002 ETH`,
`data = 0x` + hex of the UTF-8 AIT recipient address (A1 shows the exact
`transaction_data_hex`). No AITBC command performs this — it is Gap 2.

### Deposit transaction data format

The monitor (`bridge_monitor/main.py::parse_ait_recipient`) accepts two
encodings in the Ethereum tx `data` field:

1. **UTF-8 text** — the 42-char EIP-55 `0x…` AIT address as bytes;
   the wallet service emits `"0x" + address.encode("utf-8").hex()`.
2. **Raw address** — the bare 20-byte / 40-hex address.

Anything else (bad checksum, junk, empty) records the deposit as FAILED —
the ETH stays in the bridge wallet until refunded.

### Step A3 — confirm and verify

Timeline: the monitor only *sees* a deposit once it is
`BRIDGE_CONFIRMATIONS` = 3 Sepolia blocks deep (~40 s); the instruction
call above also kicked the burst poller (~3 polls/60 s). Payout seals
within ~2 AITBC blocks. End-to-end: **1–5 minutes** typical.

```bash
# ledger row on hub (operator):
ssh hub 'cd /opt/aitbc && /opt/aitbc-ops/scripts/ops/bridge-admin.sh \
  status <eth_tx_hash>'
#   expect: status completed, ait_tx_hash set

# AIT side (on node0 — the sepolia wallet is also the AIT wallet):
cd /opt/aitbc && venv/bin/python -m aitbc_cli wallet balance --name sepolia
#   expect: ~28 AIT (point-in-time figure; amount priced at
#   sealed-time oracle rates — re-check live)

# ETH side (read-only):
venv/bin/python aitbc-ops:scripts/ops/sepolia_balance.py \
  <node0-sepolia-address> 0x310dcE00270D0aC10CAccfBD636Ff07BD5648781
#   node0 down 0.002 ETH + gas; bridge up 0.002 ETH — bridge nonce is
#   outbound-only, so a deposit does not bump it (12 at the 21 Nov check)
```

## Scenario B — sell AIT (node2)

### Step B1 — estimate (read-only)

```bash
aitbc wallet bridge estimate --amount 10 --eth-address <node2-sepolia-address>
# on node2 the configured wallet daemon answers; from another host add
#   --hub-url https://<hub>   (bare origin — the bridge mount lives at the root)
```

or MCP: `eth_bridge_withdraw_estimate(ait_amount=10, eth_address=..., role="node2")`.

Expect `status: ready` and an `eth_amount` ≈ 0.0007.

### Step B2 — the withdraw send (operator, on node2)

```bash
cd /opt/aitbc
venv/bin/python -m aitbc_cli wallet bridge withdraw \
  --wallet-name default --amount 10 --eth-address <node2-sepolia-address>
# node2's funded wallet is named `default` (~23 AIT balance at the
# 21 Nov check — earlier revisions said ~92, stale); wallet password
# prompt if the wallet is encrypted

# installed entry-point equivalent (aitbc on PATH):
aitbc wallet bridge withdraw --wallet-name default --amount 10 \
  --eth-address <node2-sepolia-address>
```

**Non-interactive form:** `--password-file /etc/aitbc/default.wallet.pass`
(mode `0600`, on node2 only) or `--password-stdin` — same standard as the
deposit step above; never put the file in the repo or copy it off node2.

The CLI builds the unsigned tx via `POST /v1/bridge/withdraw/build`
(node2's wallet service is fully bridge-configured), signs it with the
**node2 AIT wallet key** — a chain key, not the ETH key — and posts it to
`/rpc/transaction`. Result payload:

```json
{"type": "BRIDGE_WITHDRAW", "from": "<node2 addr>",
 "to": "0x0000000000000000000000000000000000000000",
 "amount": <units>, "fee": <0.01 AIT in units>, "nonce": N,
 "payload": {"eth_address": "<node2 sepolia>", "amount": <units>},
 "signature": "0x…"}
```

**Who releases the ETH:** the withdrawal monitor inside hub's
`aitbc-wallet` service — it polls `/rpc/transactions?type=BRIDGE_WITHDRAW`
every 30 s, and only hub's env holds a release key
(`ETH_WALLET_PRIVATE_KEY`); node2's own monitor short-circuits on key
validation before scanning, so only hub acts. The burn itself is done by
the chain apply (debit + fee at seal), not by the monitor.

Timeline: sealed in the next block (~15 s), seen by the monitor within
one 30 s poll, ETH released immediately after. End-to-end **≤2 min**.

### Step B3 — verify

```bash
# withdrawal row lives in hub's bridge db — read it on/through hub
# (node2 cannot reach hub's loopback daemon; node2's own db never
# gets the row because its monitor has no release key):
ssh hub 'curl -s http://localhost:8108/v1/bridge/withdraw/<ait_tx_hash>'
#   expect: status completed, eth_tx_hash set
#   (or MCP: get_eth_bridge_withdrawal(ait_tx_hash=..., role="hub"))

# ETH side:
venv/bin/python aitbc-ops:scripts/ops/sepolia_balance.py \
  <node2-sepolia-address> 0x310dcE00270D0aC10CAccfBD636Ff07BD5648781
#   node2 sepolia +~0.0007 ETH; bridge wallet nonce 12 -> 13
#   (point-in-time, 21 Nov — was 0 -> 1 in the original play)

# AIT side: node2 wallet down 10 AIT + 0.01 AIT fee (burned at seal)
```

## Watching the ETH side — `aitbc eth transfers`

`aitbc eth transfers` (read-only, key-free, Sepolia only) fetches the
public Blockscout history of every fleet wallet, appends new rows to
`~/.aitbc/eth-transfers.jsonl`, and cross-checks each wallet's outgoing
count against its RPC nonce. Run it **before** and **after** each play:

```bash
# baseline — note the bridge wallet's nonce (12 at the 21 Nov check;
# re-read live) and each float balance
venv/bin/python -m aitbc_cli eth transfers
# after the play — only new rows appear; nonce and net/balance must move
venv/bin/python -m aitbc_cli eth transfers --address node0 --address bridge
```

For Scenario A expect: one new `out` row on node0 (0.002 ETH + gas),
one matching `in` row on `bridge`, `net=bal yes` on both, bridge nonce
unchanged (deposits are inbound). For Scenario B expect a new `out` row
on `bridge` (~0.0007 ETH release) and nonce +1 (12 → 13 at the 21 Nov
baseline). A `NO` flag in the
`net=bal` column or a nonce warning means stop and reconcile before
continuing.

## Rollback / refund paths

- **Deposit never detected / bad data**: the ETH sits in the bridge
  wallet; the `eth_deposits` ledger row is FAILED or absent. Refund is an
  operator action: a plain ETH send back from the bridge wallet (bridge
  key — gated custody), visible to the monitor as an outbound `refund`
  row (B-13 ledger design). The AIT side never minted, so nothing to undo
  there.
- **Deposit detected but payout failed**: `bridge_monitor.admin`
  `abandon-and-resign` / `write-off` / `manual-payout` — the ledger-first
  admin path from AGENTS.md, never a raw resend.
- **Withdraw sealed but ETH release failed** (float too low, RPC down):
  the monitor marks the row `failed` and auto-issues an AIT `TRANSFER`
  refund from the genesis/funding wallet → status `refunded`. Check with
  `list_eth_bridge_withdrawals` / `aitbc wallet bridge status`.
- **Withdraw unsealed**: a mempool BRIDGE_WITHDRAW that never seals
  simply expires — no burn happened.

## Finding — does BRIDGE_WITHDRAW seal at the current protocol version?

**Yes.** Head is ~45,7xx; v9 (signature requirement) has been live since
height 30,400 and v13/v14 only arrive at 46,100.

- **Type accepted**: `BRIDGE_WITHDRAW` is in `AUTHORITY_OPEN_TX_TYPES`
  — any funded account may submit one.
- **Signature**: it is a *user-signed* type — `v9_signature_verdict`
  exempts only `BRIDGE_LOCK`/`BRIDGE_RELEASE`/`BRIDGE_REFUND`
  (`V9_UNSIGNED_ALLOWED_TX_TYPES`), so at v9+ an *unsigned* withdraw is
  rejected (`missing_signature`) while the CLI's signed one passes
  `verify_transaction_signature`. The unsigned-exempt trio are the
  bridge-service-emitted types — the withdraw deliberately is not one.
- **Apply**: validates `payload.eth_address` (canonical 0x) and
  `value > 0`, debits AIT + fee, bumps sender nonce. ETH release is
  off-chain.
- **BNT-2 impact: none.** BNT-2 retired the unsigned *protocol-emission*
  surfaces (`queue_protocol_transfer` RPCs: staking/bounty/HTLC/
  AUTO_STAKE → HTTP 410). `BRIDGE_WITHDRAW` is never emitted there — it
  arrives signed from `aitbc wallet bridge withdraw` /
  `eth_bridge_withdraw_submit`.
- Pinned by tests: `apps/blockchain-node/tests/
  test_bridge_withdraw_state.py` (signed validation/burn/nonce, unsigned
  and malformed rejections) and `tests/unit/test_v9_type_coverage_
  replay.py` (BRIDGE_WITHDRAW in the replay set). Those are the deciding
  tests if this finding is ever doubted.

## Scenario C — escrowed AIT→ETH sell (ETH-10 phase 1)

> Gated behind `SELL_ESCROW_ENABLED=true` on the hub (default off) plus
> the escrow key slot (`SELL_ESCROW_WALLET_PATH` +
> `SELL_ESCROW_CREDENTIAL_FILE`), `AIT_SELL_ESCROW`, and
> `SELL_TREASURY_ADDRESS` in `/etc/aitbc/exchange.env` — see
> [docs/ops/sell-escrow-runbook.md](../ops/sell-escrow-runbook.md). The
> shop side runs on node2; the
> shop's wallet key never leaves node2.

### C.1 Happy path — quote, lock 10 AIT, release, settle

```bash
# on node2 — quote hits the hub wallet service over HTTP.
# --hub-url sends NO API key by design (#4779): the edge injects
# X-API-Key for the gated bridge reads, so never point it at the bare
# wallet port — :8108 answers "Missing API key". Use the bare edge
# origin; on the hub itself omit --hub-url (local daemon + local key).
aitbc wallet bridge sell quote --amount 10 \
  --eth-address <node2-sepolia-addr> --hub-url https://<hub>
# → quote_id sellq_…, eth_amount, expires_at (+15 min), escrow_address

# on node2 — lock signs TRANSFER→AIT_SELL_ESCROW locally (node2's own
# wallet key) and submits to node2's own chain RPC
aitbc wallet bridge sell lock --quote-id sellq_… --wallet-name <shop>

# status until settled — locked → released → settled
# (status/list are public reads — no key needed on any path)
aitbc wallet bridge sell status --id sellq_… --hub-url https://<hub>
```

Sandbox note: the A2 hub edge is plain HTTP on :80 — use
`--hub-url http://<hub-container-ip>` (e.g. `http://10.103.5.113`), or
run the quote/status commands inside `aitbc-test-hub` with no
`--hub-url` at all.

Expected ledger trace on hub (`bridge_deposits.db`, read-only inspection):

- `bridge_sell_quotes` row: `quoted` → `locked` (or `expired`+requote).
- `bridge_sell_locks` row: `locked` → `releasing` (nonce+hash persisted
  pre-broadcast) → `released` (ETH tx hash) → `settling` → `settled`
  (`settle_tx_hash` = escrow→treasury TRANSFER on the AIT chain).
- Sepolia: one `out` on the bridge wallet (`amount` = quote's
  `eth_amount`, ≤ `SELL_MAX_ETH_PER_TX`).

### C.2 Forced failure — stale quote parks, deadline refunds

```bash
aitbc wallet bridge sell quote --amount 10 --eth-address <addr> --hub-url https://<hub>   # edge origin, never :8108
# two distinct failure legs — see below; the naive "wait out the quote"
# path is refused client-side.
```

- **Expired quote (corrected 14 Dec, replay on #2056):** once the quote row
  flips to `expired` — `SELL_QUOTE_EXPIRY_SECONDS` is 900 s — `sell lock`
  refuses before submitting: `Quote <id> is expired, not quotable for a
  lock`. The `requoted=1` live-rate path still exists, but server-side and
  only for a lock whose tx *seals* after `expires_at` while the quote row
  still reads `quoted` — i.e. submit just before expiry and let
  seal-depth/poll lag carry it over; there is no deliberate CLI way to
  land it.
- **Stale feed:** with the price feed older than `BRIDGE_PRICE_MAX_AGE`, a
  lock parks `stale_price` while still escrowed; on feed recovery it
  releases, and if `SELL_RELEASE_DEADLINE` (1 h) passes first, the
  `sell_escrow_monitor` fires the escrow→shop refund automatically
  (hub-custody escrow key) — expect `status=refunded` with
  `refund_tx_hash`.
- **Sandbox note (corrected 16 Dec, #4791):** funding `AIT_SELL_ESCROW`
  has a CLI path — treasury is listed in `SELL_ESCROW_FUNDING_SOURCES`:

  ```bash
  aitbc transactions send --from treasury --to <AIT_SELL_ESCROW> --amount 0.05
  ```

  The stale-feed / deadline-refund half itself was not played on sandbox.

Verify with `aitbc wallet bridge sell status --id …` or
`GET /v1/bridge/sell/list` on the hub wallet service.

## Scenario D — signed exchange orders (ETH-11 phase 2)

> Hub-side order book with real node identities. Orders are **unfunded**
> — placing one moves no funds, a match books a `trades` row, and nothing
> settles on-chain (funded settlement is phase 3 / ETH-16). The point of
> the play: signatures, the exchange-scoped nonce, the registry, and the
> cancel path all work end-to-end against the live hub.
>
> Prerequisites: the hub exchange runs `EXCHANGE_REQUIRE_SIGNED_ORDERS`
> (default on); the hub operator has seeded `node_registry` labels from
> the fleet wallet table. Signing happens **on each node with its own
> wallet** — `aitbc exchange …` resolves `exchange_service_url` from
> `HUB_EXCHANGE_URL`/`HUB_DISCOVERY_URL` in `/etc/aitbc/*.env` (or pass
> `--exchange-url http://<hub>:8106`). The discovery-derived default is the
> bare `https://<hub>` origin — the signed-order routes publish at their
> natural `/api/*` paths; `/exchange/` is the wallet service's mount.
>
> Sandbox notes (replayed 14 Dec): `node register` only *claims a seeded
> label* — wallets without one (`sepolia`, `operator`) are refused;
> `user1`/`default` and `user2` are seeded as `sandbox-user1`/`sandbox-user2`
> and user2's wallet lives in `/root/.aitbc/wallets`
> (`AITBC_WALLET_DIR`). Order prices must sit inside the hub's oracle band
> (`exchange order place` refuses `Price outside oracle band`; the sandbox
> band was 0.000084–0.000103 ETH/AIT, so the 0.000083/0.001 examples below
> need in-band prices there). Sell quote/lock/status calls need a
> wallet-service key (`WALLET_API_KEY`) — the sandbox nginx does not inject
> one. `exchange order cancel` takes the ORDER_ID **positionally** (no
> `--order-id` flag). The `/api/trades/recent` tape can stay `[]` after
> fills — verify settlement through `exchange verify`, not the tape.

### D.1 — place and cross signed orders

```bash
# on node2 — claim the seeded registry row (signs exchange_register locally)
aitbc exchange node register --wallet <node2-wallet> --password-file ~/.aitbc-wallet-pw

# on node2 — sell offer: signed envelope, exchange-scoped nonce from the hub
aitbc exchange order place --side SELL --amount 10 --price 0.000083 \
    --wallet <node2-wallet> --password-file ~/.aitbc-wallet-pw

# on node0 — the same, buy side; the two orders cross on the hub book
aitbc exchange node register --wallet <node0-wallet> --password-file ~/.aitbc-wallet-pw
aitbc exchange order place --side BUY --amount 4 --price 0.000083 \
    --wallet <node0-wallet> --password-file ~/.aitbc-wallet-pw
```

Verify (any host, read-only):

```bash
aitbc exchange order my --wallet <node2-wallet>   # own orders + next nonce
aitbc exchange trades                             # tape row names buyer+seller labels
curl -s http://<hub>:8106/api/exchange/nodes      # registered-node board
curl -s http://<hub>:8106/api/orders/orderbook    # remaining sell depth: 6 AIT
```

Expected: the buy fills against the sell — `trades` carries
`buyer_address`/`seller_address`/`fee_ait`, node2's sell shows
`remaining=6` (`filled=4`), and `order my` reports the advanced
`next_nonce`. Nothing on Sepolia or the AIT chain changes — the book is
display-only by design this phase.

### D.2 — cancel and replay behaviour

```bash
# cancel the open remainder; the signed cancel races any fill under the
# same SQLite write lock — loser gets a deterministic 409
aitbc exchange order cancel <order-id> --wallet <node2-wallet> --password-file ~/.aitbc-wallet-pw
```

Re-submitting the *same* place command after a crash returns the recorded
order (the `(address, envelope_hash)` dedupe), while a *different* order
reusing a consumed nonce is 409 — that is the replay guard, not a bug.

## Scenario E — funded exchange orders (ETH-19 phase 3, dark)

> Same book, now with money. Requires `EXCHANGE_SETTLEMENT_ENABLED=true` on
> the hub exchange *and* the wallet-side settlement monitor, plus
> `AIT_SELL_ESCROW` and `BRIDGE_ETH_ADDRESS` set to EIP-55 checksummed
> addresses — placement refuses 503 on a missing destination, and
> `/readyz` reports `settlement_envs` while they are absent. The same
> outcome is also observable: a refused order never burns `account_nonce`.

### E.1 Buyer prepay (node0)

Prerequisite on the sandbox: the node's registry row needs a payout
address first — `aitbc exchange node set-payout --eth-address <own
sepolia address>` — otherwise `prepay deposit --send` is refused
(`registry payout eth_address None does not match the sending wallet`),
and the prepay account needs Sepolia-side ETH on anvil before funding:
`aitbc wallet eth-send --wallet sepolia --to <prepay-addr> --amount-eth
0.01 --chain-id 11155111 --confirm`.

```bash
aitbc exchange order place --side BUY --amount 1 --price 0.001 \
    --wallet <node0-wallet> --password-file ~/.aitbc-wallet-pw
# response carries funding={type:"eth_prepay", tag:"EXCHANGE_DEPOSIT:<node0>",
#   bridge_eth_address:"0x…", needed_eth:"0.001"} and the CLI prints it
```

Send `needed_eth` (plus a little headroom) on Sepolia to
`bridge_eth_address` with the printed tag as tx input data — the same
hand-built-send caveat as gap #2 below. `aitbc-bridge-monitor` records it
`exchange_prepay` (terminal — never enters the mint path, dust floor
bypassed); the settlement monitor then posts `prepaid_credit` and the
order flips `funded`. The credit is idempotent on `eth_tx_hash`.

### E.2 Seller lock (node2)

```bash
aitbc exchange order place --side SELL --amount 10 --price 0.001 \
    --wallet <node2-wallet> --password-file ~/.aitbc-wallet-pw
# funding={type:"ait_lock", escrow:"0x…", payload:"sell_quote=<id>",
#   required_ait:"10 + fee"}
```

Send a chain `TRANSFER` of ≥ `required_ait` AIT to `escrow` with
`payload.sell_quote=<id>` **from the node's own wallet** — the monitor
credits a lock only when sender (canonicalized) equals the order owner; a
stranger's lock earns an `order_refund`, not backing.

### E.3 Match and settle

When the orders cross, `trades` gets the row and the settlement monitor
drives it: AIT sweeps escrow→buyer, ETH releases bridge→seller's
registered payout address, and the `EXCHANGE_FEE_PCT` treasury leg runs
only when it converts to at least one chain unit. Lock remainders at or
below the sweep fee are logged and left in escrow rather than refunded.

### E.4 Verify

```bash
ssh hub 'venv/bin/python /opt/aitbc/scripts/exchange/exchange_verify.py \
    --db /var/lib/aitbc/data/exchange/exchange.db \
    --bridge-db /var/lib/aitbc/data/bridge_deposits.db \
    --bridge-address "$BRIDGE_ETH_ADDRESS" \
    --ait-rpc "$BLOCKCHAIN_RPC_URL" --escrow-address "$AIT_SELL_ESCROW"'
```

Read-only: DB-internal invariants, the bridge prepay cross-check, the
Sepolia settlement legs, and the escrow lock/sweep history. `FAIL` rows
block reopening the book; `WARN` marks unsealed or still-pending work.
Also `aitbc eth transfers <addr>` on both nodes and
`sepolia_balance.py --json` on the seller payout address.

### E.5 Abort conditions

Any `FAIL` from the verifier; a funded order whose backing/lock never
appears on-chain; a trade settled on the tape with a missing or reverted
settlement leg; a prepaid balance the endpoint and the ledger disagree on.

## Gaps — steps with no CLI/MCP command

| # | gap | current path |
|---|---|---|
| 1 | **FIXED 21 Nov** — node0's `exchange.env` now carries `ETH_WALLET_ADDRESS`/`ETH_NETWORK`/`ETH_RPC_URL` and `POST /v1/bridge/deposit` + `aitbc wallet bridge deposit` work on node0 (used live). node1 remains unverified. | resolved — no longer a gap on node0 |
| 2 | No CLI/MCP command sends an ETH tx crediting an AIT address **other than the sender's** — `wallet bridge deposit` hard-binds recipient = signing wallet. A deposit for someone else's AIT address needs a hand-built ETH tx (`data = 0x` + utf8-hex of the recipient). The phase-3 `EXCHANGE_DEPOSIT:<addr>` prepay tag is the same mechanism: input data = the printed tag, `to` = `bridge_eth_address`. | manual ETH send |
| 3 | No CLI/MCP deposit-status tool — only withdraw status exists (`bridge status`, `get_eth_bridge_withdrawal`). Deposit verification is `bridge_monitor.admin status <eth_tx_hash>` on hub or `GET /v1/bridge/deposit/by-recipient/<addr>` on a wallet service. | ssh/curl |
| 4 | `aitbc wallet bridge status` reads the **local** wallet db — withdraw rows exist only on hub; remote hosts cannot reach its loopback daemon, so status checks go through `ssh hub` or MCP `host=`/`role=hub`. | ssh/MCP |
| 5 | Faucet funding and any bridge-wallet refund send have no command — operator wallet/browser actions by design. | manual |
| 6 | `sepolia_balance.py` reports `latest`-only; a pending-vs-sealed nonce gap (stuck outbound tx detector) is a possible follow-up flag. | — |
| 7 | **FIXED 16 Dec** — B1's withdraw estimate had no CLI command (raw `curl`/`http call` only); `aitbc wallet bridge estimate --amount … --eth-address … [--hub-url …]` now wraps `POST /v1/bridge/withdraw/estimate`. | resolved — `wallet bridge estimate` |
