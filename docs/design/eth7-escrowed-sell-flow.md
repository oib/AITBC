# ETH-7 — Escrowed AIT→ETH sell flow (design, Sepolia only)

> **Status:** Phase 1 implemented (ETH-10)

Date: 2026-10-13 · revised 2026-10-14 (ETH-10 build landed, ETH-14
release semantics) · Status: **phase 1 implemented (ETH-10) — dark
behind `SELL_ESCROW_ENABLED`; phase 2 post-settle** ·
Network: Sepolia (chainId 11155111) exclusively until the v1 switch.

The shop (node2) holds earned AIT and wants ETH. Counterparties do not
trust the shop; they do trust the hub. Today `BRIDGE_WITHDRAW` **burns**
the shop's AIT at seal
(`state/state_transition.py:1897` — debit `value + fee`, `0x0`
recipient never credited) and the hub releases ETH *afterwards*. If the
release fails, a second hot key (genesis/funding wallet) has to refund
from a different balance. The escrow design replaces the irreversible
burn with a **visible, reversible lock**: AIT sits in a published
escrow address while the ETH leg is in flight, and returns to the shop
on failure or timeout.

## Recommendation (first, per scope)

**Phase 1 — built as ETH-10, zero consensus change.** A dedicated
**keyed** escrow address `AIT_SELL_ESCROW` whose AIT key lives in hub
custody (ops-signer slot, not the genesis key and not the bridge payout
key). The lock is an ordinary signed `TRANSFER` shop → escrow — an
open user type at every current protocol version
(`admission_authority.py:49`, payload-carrying — the existing refund
path already sets `payload.reason`). A hub-side *sell monitor*
(`sell_escrow_monitor.py`, beside `bridge_withdraw_monitor.py`) watches
inbound locks, quotes-then-releases ETH through the shared release
path — post-ETH-14 that means estimateGas + receipt verification
(`_release_eth_for_lock`), not a fixed limit — and signs the escrow
leg's settle/refund `TRANSFER` itself. Every step is either an
existing tx type or a service action.

**Phase 2 — post-settle (after the 46,100 activation has bedded in).**
Move to a *keyless* protocol escrow `aitbc.bridge.sell.escrow`
(`protocol_escrow.py` pattern — no private key exists, so release
cannot be forged via `/rpc/transaction`) with a node-internal
origination path for the release/refund leg. That origination is
consensus-adjacent and is **marked post-settle** throughout; BNT-2
retired the open `queue_protocol_transfer` surface that used to let
services originate such transfers, so a keyless escrow cannot be
released by any RPC today.

Buyer-facing escrowed purchases (a buyer sends ETH to the bridge wallet
and the hub releases the shop's *locked* AIT to the buyer) are **phase
2 / later** — see §7; they reuse the same lock state machine but add a
buyer-binding leg this design deliberately does not spec yet.

## 1. State machine

Core states: `quoted → locked → released → settled`, with `refunded`
and `failed` as terminal escapes. The ETH-10 build adds the
intermediate states the failure modes need: `releasing` (broadcast,
unproven), `refund_pending` (release provably never landed, sweep not
yet in flight), `needs_review`/`needs_review_sweep` (unverifiable
outcomes parked for the operator), `queued_reserve`/`stale_price`
(waiting on float or a fresh feed), `queued_fee_settle`/
`queued_fee_refund` (escrow fee float short), `orphaned` and `expired`.

| transition | trigger | persisted | third-party-visible proof |
|---|---|---|---|
| `quoted` | shop calls `POST /v1/bridge/sell/quote` | quote row: id, shop AIT addr, ETH addr, `ait_amount`, `rate_usd`, `fee_ait`, `eth_amount`, `expires_at`, price-feed block/time | quote JSON (signed receipt string is enough — hash of row + hub MAC or ed25519 signature) |
| `locked` | shop's signed `TRANSFER` seals on-chain to `AIT_SELL_ESCROW` with `payload.sell_quote=<id>` | lock row: `ait_tx_hash` (UNIQUE), sender, amount, quote_id, lock height | the on-chain transfer — anyone can show the escrow balance grew |
| `releasing` (as-built) | monitor broadcasts the ETH send — intent persisted at broadcast: `eth_tx_hash` + nonce + `released_at` | release intent row | nothing yet — a broadcast echo is not payment proof (ETH-14) |
| `released` | a status-1 receipt for the recorded hash verifies at `BRIDGE_RELEASE_CONFIRMATIONS` depth (default = `BRIDGE_CONFIRMATIONS`, 3) — written **only** by the verify path | verified receipt | Sepolia tx from the bridge wallet to the shop's ETH address |
| `settled` | monitor signs escrow → hub-treasury `TRANSFER` (the AIT leg completes: shop sold it) | settle tx hash, `completed_at` | escrow → treasury transfer on the AIT chain |
| `refunded` | release **provably** never landed (`refund_pending` → sweep), quote expires unclaimed, or deadline passes without ETH send | `refund_tx_hash`, reason, `refunded_at` | escrow → shop transfer on the AIT chain |
| `failed` | refund itself fails, or a row needs operator write-off | `error`, `failed_at`, admin notes | ledger row via `wallet bridge sell status` |

`locked → released` is the only transition that spends ETH;
`released → settled` is bookkeeping on the AIT side and can never be
reordered before `released` (the escrow sweep requires a confirmed
`eth_tx_hash`). An ETH-leg outcome that cannot be proven either way
(RPC failures, ambiguous nonce) parks `needs_review` and is re-checked
every poll — **never auto-refunded**; an absence-only view younger
than `ETH_RELEASE_ABSENCE_GRACE_SECONDS` (default 600) reads `unknown`,
so a just-broadcast release can never trigger a refund (ETH-14b).
The live recovery procedure for a failed or stuck release is
`docs/ops/withdraw-release-runbook.md` — deliberately not duplicated
here.

## 2. Quote

- `POST /v1/bridge/sell/quote {ait_amount, eth_address}` → returns
  `{quote_id, rate, fee_ait, eth_amount, expires_at}` computed from the
  Chainlink Sepolia ETH/USD feed + `AIT_USD_FIXED_PRICE=0.28`
  (`price_api.py:211`), stored on the row.
- **Expiry: 15 minutes.** The shop must get its lock tx *broadcast*
  inside the window; the monitor accepts a lock for an expired quote
  only at the current re-quoted rate (which it re-computes and records
  — the shop sees `requoted: true` on the status row).
- **Locked into the quote**: rate (ETH/USD price at quote time), fee,
  computed `eth_amount`. What is NOT locked: Sepolia gas (paid by the
  bridge wallet, priced at send time).
- **Stale feed**: if `updatedAt` on the Chainlink round is older than
  `BRIDGE_PRICE_MAX_AGE` (new env, default 2 h on Sepolia) the quote
  endpoint 503s rather than pricing off a dead feed; the monitor
  re-checks feed freshness at release time and parks the row
  `stale_price` (a pending sub-status, still escrowed) rather than
  releasing at a quote whose basis went stale.

## 3. Lock mechanism — comparison

| | (a) keyed escrow `TRANSFER` | (b) current `BRIDGE_WITHDRAW` burn | (c) keyless protocol escrow |
|---|---|---|---|
| tx type | `TRANSFER` (open, signed) | `BRIDGE_WITHDRAW` (open, signed — `v9_policy` requires a top-level sig) | `TRANSFER` lock; release needs **node-internal origination** |
| signed user type today | yes | yes | lock yes — **release no** (BNT-2 retired the origination RPC) |
| consensus change | none | none | yes — a release-origination path in the node; **post-settle** |
| reversibility | full — refund is escrow → shop | none — burn is final; refund needs a *second* funding source + second hot key | full, once the release path exists |
| counterparty visibility | escrow balance on-chain | none — burn is one-way | best — keyless, cannot be signed away |
| hot keys on hub | escrow key + release key | release key + genesis refund key | release key only |

**Recommendation: (a) now, (c) post-settle.** (a) delivers the trust
property — the lock is visible and reversible — with only service-side
code. (b) stays as the legacy path behind `BRIDGE_WITHDRAW` for
compat; the doc's recommendation is to route new sells through the
escrow and leave `BRIDGE_WITHDRAW` enabled-but-discouraged until (c)
ships.

Lock binding detail: `payload.sell_quote = <quote_id>` on the lock
`TRANSFER` identifies the quote. Rows without a matching live quote
are auto-refunded after `SELL_LOCK_ORPHAN_BLOCKS` — no silent holds.

## 4. Float and caps

- **Per-release cap**: `SELL_MAX_ETH_PER_TX` (new env; suggested 0.01
  ETH ≈ 20% of the 0.05 float) AND `BRIDGE_MAX_PAYOUT_FRACTION`
  (0.5, `main.py:96`) applied to the float — the stricter binds.
- **Daily cap**: `SELL_MAX_ETH_PER_DAY` (new; suggested 0.03 ETH/day) —
  a stolen release key drains at most one window before the ledger
  shows it.
- **Reserve floor**: existing `ETH_WITHDRAW_MIN_RESERVE=0.005` stays;
  `available = balance − pending_reserve` already subtracts in-flight
  rows (`bridge_withdraw_monitor.py:229` — the shared sum now also
  counts sell-side pending ETH so both directions see one float). As
  built, the sell-lock reserve excludes `failed` via
  `_SELL_RESERVE_STATUSES` (`bridge_db.py:974`) — the wart this design
  flagged. The legacy wart itself still stands:
  `get_pending_withdrawals` counts `failed` rows toward the reserve
  (`bridge_db.py:684`) — a failed withdrawal row parks float until
  refunded.
- **Queueing**: insufficient float → row sits `insufficient_reserve`
  (existing status) and the monitor retries each poll; the shop sees
  `status: queued_reserve` + the deficit in `sell status`.
- **Float top-up**: an operator send to the bridge wallet from a
  `BRIDGE_FUNDING_SOURCES` address lands as a `FUNDING` ledger row —
  never a deposit, never paid out (AGENTS.md funding rule). Top-ups
  from any other address are treated as deposits and FAIL — keep the
  allowlist current.

## 5. Timeouts

| state | deadline | on expiry |
|---|---|---|
| `quoted` | 15 min | quote row → `expired`; a late lock is re-quoted or refunded |
| `locked` (awaiting release) | `SELL_RELEASE_DEADLINE` — suggested 1 h | monitor refunds escrow → shop, marks `refunded` |
| `releasing` (awaiting confirmations) | re-checked every poll; absence-only views grace for `ETH_RELEASE_ABSENCE_GRACE_SECONDS` | proven `sent` → `released`; proven `not_sent` → `refund_pending` → refund sweep; `unknown` past grace → `needs_review` (parked, keeps re-checking — **no automatic ETH re-send**; recovery is operator-gated per `docs/ops/withdraw-release-runbook.md`) |
| orphan lock (no quote) | `SELL_LOCK_ORPHAN_BLOCKS` (suggest ~150 blocks) | auto-refund; alert if it repeats (probing) |
| any `failed` | — | operator `write-off` after review; never auto-forgotten |

A lock nobody resolves cannot strand value *while the hub is honest
and running*: the deadline refund is a monitor action, and if the
monitor itself is down the deadline is evaluated on restart — the
delayed refund is then a liveness property, not a lost one. That
guarantee is hub automation, not a protocol guarantee: the hub holds
the escrow key, so a hub that stays down — or acts dishonestly — can
hold the locked AIT indefinitely. Only the phase-2 keyless escrow
makes the refund enforceable on-chain; until then "delayed, never
held" means "delayed for as long as the hub is operating". Escrow
balance anomalies (lock without row, row without lock) emit the same
`net=bal` alert channel ETH-6's transfer log surfaces.

## 6. Failure matrix

| failure | behaviour |
|---|---|
| hub crash between lock and ETH release | lock row persists; on restart the monitor re-scans confirmed transfers to the escrow address and resumes `locked` rows. The shop's AIT stays visibly locked — never burned. |
| ETH send succeeds, AIT settle fails | `released` row holds the `eth_tx_hash`; settle is retried idempotently (escrow → treasury transfer re-issued; the settle tx is deduplicated on `sell_id` via a UNIQUE column). |
| ETH send succeeds, DB write fails | **the real duplicate-release risk — fixed by ETH-14.** `_release_eth_for_withdrawal` now persists the release intent (`releasing` + nonce + deterministic `eth_tx_hash`) *before* broadcast (`bridge_withdraw_monitor.py:421`), and `completed`/`released` is written only on a verified status-1 receipt — the crash window can no longer produce a row that "refunds on top of released ETH". Design rule as built: **persist intent before broadcast; verify the receipt before any terminal status**; on recovery a `releasing` row is re-proven on-chain first — never re-sent blindly, and a refund requires a proven `not_sent`. |
| double submit of the same lock | `ait_tx_hash` UNIQUE on the lock row — second insert is a no-op (`INSERT OR IGNORE`); duplicate polls already skip via `get_withdrawal_by_ait_tx_hash`. |
| refund tx fails | row → `failed` with `error`; retried on a backoff (`next_retry_at` pattern from `eth_deposits`); funds stay escrowed, not burned — refund is always possible later. |
| monitor restarts mid-flight | every state is derivable: `locked` rows rescan the chain, `released` rows re-read their receipt, `settled/refunded` are terminal. `_ensure_db` + UNIQUE keys make replays idempotent. |
| Sepolia reorg > 3 confs | release rows re-verify `eth_getTransactionReceipt` each poll until `settled`; a dropped/reverted ETH tx proves `not_sent` → `refund_pending` → refund sweep — there is **no automatic ETH re-send** (ETH-14/14b); an ambiguous outcome parks `needs_review` and an operator retries deliberately via `withdraw_admin` (`docs/ops/withdraw-release-runbook.md`). The AIT lock row anchors on `block_number` seen at confirmation — a reorged lock is treated as never-locked (auto-unlock path, no ETH sent). |
| RPC down (either side) | poll cycle skips with a logged error; deadlines are evaluated on successful polls, not wall-clock, so an outage cannot trigger a wrongful refund. |

## 7. Buyer-facing variant — later phase

A buyer who does not trust the shop sends ETH to the bridge wallet
(`to == bridge`, `data = quote_id`), the hub confirms the deposit 3
blocks deep, then signs escrow → **buyer's AIT address**. This reuses
`locked → released → settled` verbatim with the beneficiary swapped,
but it needs: buyer-bound quotes (buyer identity ≠ shop), anti-
front-running (the ETH `data` field is public — a quote must bind the
buyer's AIT address *and* the expected sender), and refund rules for
wrong-amount sends. **Out of scope for phase 1** — spec it once the
sell escrow has run live; do not implement before phase 2.

## 8. Reconciliation

- **ETH-6 log** (`aitbc eth transfers`): every leg appears — shop's
  lock is `in` on no watched wallet but `out` on `node2`; the ETH
  release is `out` on `bridge`; top-ups are `in` on `bridge`. The
  `net=bal` column is the tripwire: a release without a row, or a row
  without a release, breaks net=balance immediately.
- **B13 `bridge_outbound`**: releases land as `kind='refund'` if the
  shop's ETH address ever deposited, else `unidentified` — per ETH-4,
  `unidentified` is the honest answer until a dedicated `sell_release`
  kind exists. Add `kind='withdrawal'` mapping for releases to a
  configured operator/escrow set, `kind='opening_balance'` for the
  float carried in (the ETH-4 sweep precedent), and
  `kind='operator_transfer'` for treasury sweeps — the three kinds
  ETH-4 showed the ledger needs.
- The AIT side reconciles through the escrow address itself: locked =
  sum(unsettled locks), settled + refunded = total outflow; any
  escrow-balance residue other than the pending sum is an alert.

## 9. Key custody — options, sized

| option | blast radius on key theft | cost |
|---|---|---|
| caps only (recommended, phase 1) | one release ≤ `SELL_MAX_ETH_PER_TX`; daily ≤ `SELL_MAX_ETH_PER_DAY`; float floor keeps ≥ reserve | env vars + ledger accounting — ships with phase 1 |
| separate release key | ETH release key ≠ escrow key ≠ payout key: stealing any one can't move the others' assets; escrow key on ops-signer (never in a wallet env file) | one more custody slot — already the ops-signer pattern |
| Safe / 2-of-3 release | release needs two signers — removes the single hot key entirely | contract deploy + ops friction; **evaluate at float > 1 ETH**, not before |
| time-delayed releases | releases > X sit in a `queued_delay` state for N blocks — an attacker is visible before value moves | adds latency; pairs well with the Safe |

Phase 1 ships caps + separate keys. The Safe and delay gate are sized
options for when the float is real.

## 10. Test plan

- **Unit** (new `test_sell_escrow_monitor.py`): quote expiry; lock
  without quote → orphan refund; double-submit dedupe on
  `ait_tx_hash`; insufficient-reserve queueing; receipt-verified
  recovery (the duplicate-release case); deadline refund; settle
  idempotency on monitor restart.
- **Sepolia scenario** (extends scenario 59, node2 as shop): quote →
  lock 10 AIT → ETH release → settle; a forced-failure run
  (deliberately stale quote) → refund. Verify each leg with
  `aitbc eth transfers` + `sepolia_balance.py` (net=bal `yes`) and the
  hub ledger row.
- **Abort conditions**: `net=bal NO` on any wallet; nonce mismatch
  warning; a `locked`/`released` row older than its deadline; any
  second ETH send sharing an `ait_tx_hash`; escrow balance ≠ pending
  sum at any checkpoint. On abort: monitor stops releasing (rows stay
  escrowed — the safe state), alert fires, operator resolves.

## 11. Code changes — none consensus; **landed as ETH-10**

The table below is the original sizing estimate, kept as the record of
what was planned. All of it exists on main today (sell monitor,
tables, routes, CLI) plus `withdraw_admin.py` (ETH-14).

| file | Δ (estimate) | what |
|---|---|---|
| `apps/wallet/…/bridge/sell_escrow_monitor.py` | ~300 new → ~1100 as-built | poll loop, lock scan, quote/deadline checks, release + settle/refund signing calls into ops-signer |
| `apps/wallet/…/bridge/bridge_db.py` | +60 | `bridge_sell_locks` + `bridge_sell_quotes` tables; pending-reserve query *excluding* `failed` |
| `apps/wallet/…/bridge/bridge_routes.py` | +120 | `/sell/quote`, `/sell/status/<id>`, `/sell/list` |
| `apps/wallet/…/bridge/price_api.py` | +25 | `BRIDGE_PRICE_MAX_AGE` staleness gate on the Chainlink round |
| `apps/wallet/…/bridge/bridge_withdraw_monitor.py` | +15 → landed via ETH-14/14b | persist release intent (nonce + deterministic `eth_tx_hash`) *before* broadcast + per-poll receipt re-verify (fixed the duplicate-release edge in the shared path) |
| `cli/aitbc_cli/commands/wallet/bridge.py` | +80 | `aitbc wallet bridge sell quote/lock/status` |
| `docs/ops` + `docs/scenarios` | +60 | sell-escrow runbook + scenario steps |
| ops-signer env | config | `AIT_SELL_ESCROW` address + key slot |

**As-built notes (phase 1, post-review hardening)** — where the
implementation deliberately goes beyond this table:

- **Escrow sweeps are serialized and seal-gated.** At most one
  `settling`/`refunding` row is in flight; a row only leaves that state
  when its outflow is found *sealed* on chain, matched on nonce +
  recipient + amount + `payload.sell_ref`. A broadcast returning a hash
  is not final — it is just "sent". A foreign transaction occupying the
  recorded nonce resolves the row to `needs_review_sweep`, never a blind
  re-send.
- **The escrow carries a fee float.** Every sweep spends the moved
  amount + the standard 0.01 AIT fee, so the escrow account is seeded
  with a small AIT balance (`SELL_ESCROW_FUNDING_SOURCES` marks top-up
  senders so the seed is never mistaken for an orphan lock). A short
  balance parks the row `queued_fee_settle`/`queued_fee_refund` with the
  deficit — never fails, never signs blind.
- **Locks bind to the quoting shop.** A sealed transfer carrying a live
  `sell_quote` whose sender differs from the quote's `shop_ait_address`
  is recorded `orphaned` — refunded to the actual sender — and never
  consumes the quote.
- **The lock scan is unbounded.** `/rpc/transactions` has no offset
  pagination; the monitor passes `limit=0`, which skips truncation
  server-side, so a busy window of any size cannot hide a lock.
- **`CHAIN_ID` has no default.** Missing env ⇒ the monitor refuses to
  sign rather than fall back to `ait-localnet`.
- `refund_pending` holds rows whose ETH release provably never landed —
  open until the refund sweep is in flight (the sweep itself is
  serialized, so the row waits rather than racing a second escrow
  spend).
- **The ETH release leg is receipt-gated (ETH-14).** `_release_eth_for_lock`
  persists `releasing` + nonce + deterministic `eth_tx_hash` before
  broadcast; `_handle_inflight` re-verifies every poll and writes
  `released` only on a status-1 receipt at
  `BRIDGE_RELEASE_CONFIRMATIONS` depth. Gas is `eth_estimateGas` ×
  `ETH_WITHDRAW_GAS_MARGIN` (default 1.25, cap `ETH_WITHDRAW_GAS_MAX`
  300 000) — a fixed limit is gone after a fresh-account send needed
  ~207 k gas post-Glamsterdam. Proven `not_sent` → `refund_pending` →
  refund sweep; unverifiable → `needs_review` parked (absence grace
  `ETH_RELEASE_ABSENCE_GRACE_SECONDS`, default 600 — ETH-14b). Operator
  recovery: `docs/ops/withdraw-release-runbook.md`.

**Post-settle (after 46,100 is live and quiet)**: keyless escrow
`aitbc.bridge.sell.escrow` + a node-internal origination path for its
release/refund (new tx types or a gated internal surface), and the
buyer-facing variant of §7. Nothing in this list is implemented by
this design.

## Sovereignty check (operator rule, 13 Oct)

Every node is wallet-sovereign: no host may hold, receive, use, sign
for, or read another node's wallet key, password or keystore, and no
step may need SSH trust between nodes. Per-step key location:

| step | key lives on | signs | only verifies |
|---|---|---|---|
| quote request | — (no key) | nobody — unsigned POST | hub computes the quote |
| lock | shop node | shop signs `TRANSFER`→`AIT_SELL_ESCROW` on its own host | hub, on-chain (sealed tx + `sell_quote` payload) |
| ETH release | hub | hub signs the Sepolia send with its own ETH release key | shop + anyone via explorer |
| settle sweep | hub | hub signs escrow→treasury with the dedicated escrow key | shop + anyone via chain |
| refund sweep | hub | hub signs escrow→shop with the same escrow key | shop + anyone via chain |
| buyer variant (§7, phase 2) | buyer node | buyer signs its own Sepolia ETH send to the bridge wallet | hub via RPC/explorer receipt |

The hub's key material is limited to: its bridge payout key, its ETH
release key, its own float wallets, and (per decision (a) below —
DECIDED 13 Oct 2026) the dedicated `AIT_SELL_ESCROW` key. It never holds, receives
or uses a node's key material; it never signs on behalf of a node —
every node-originated value movement is signed by the node itself on
its own host; it never calls a node's wallet service or reads its
wallet files — locks and deposits are proven from sealed chain data
and the public explorer, not by querying the sender; and no step needs
SSH between nodes — all node↔hub traffic is a signed envelope over
HTTP plus on-chain data.

Stated plainly: `AIT_SELL_ESCROW` is a **hub-held escrow key, not a
node wallet**. The hub can move AIT that a shop has locked into it,
and only that AIT — the shop's own wallet key never leaves the shop's
node, and nothing in the flow ever asks for it. The key is dedicated:
its only permitted action is sweeping `AIT_SELL_ESCROW`'s balance —
exclusively AIT placed there by shops' own signed lock transfers — to
treasury (settle) or back to the locking shop (refund). It is
generated and held separately from the bridge payout key, the ETH
release key and the genesis key; §4's per-release and daily caps
bound it; and the phase-2 keyless escrow remains the long-term target
that retires this key.

**What the shop trusts the hub with, and for how long**: exactly the
AIT it locked into escrow — nothing else — and only inside a bounded
window. Before locking, the shop trusts the hub with nothing (the
15-minute quote window costs it a signature on a lock it chooses to
make). After the lock confirms, the exposure is capped by
`SELL_RELEASE_DEADLINE` (~1 h): the hub must release the ETH or let
the deadline fire an escrow→shop refund. An orphaned lock is refunded
after ~150 blocks; a lock that outlives its window without release is
swept back by the deadline refund — worst case a delayed refund, but
only for as long as the hub is operating: while the hub holds the key
the refund is hub automation, and a down or dishonest hub can hold the
locked AIT (§5). The phase-2 keyless escrow is what makes the refund
enforceable on-chain. The shop's maximum exposure is therefore one
locked amount whose size is bounded by the caps (§4) and publicly
verifiable on-chain the whole time — but the *deadline* bound is a
hub-automation guarantee, not a protocol one: the deadline refund
fires only while hub automation is running, so a down or dishonest
hub can hold the locked AIT past it. Phase 1 exposure is thus "one
locked amount until a live hub refunds", bounded in time only by hub
liveness — the keyless escrow is what removes that caveat.

## Operator decisions needed

(a) **Keyed escrow now vs waiting for keyless post-settle — DECIDED
13 Oct 2026, operator reply verbatim: "a".** The keyed
`AIT_SELL_ESCROW` is hub-owned custody infrastructure, kept as
designed, under these conditions: the key can move only AIT that
shops locked with their own signed transfers — to treasury (settle)
or back to the locking shop (refund) — and never a node wallet; it is
generated and held separately from the bridge payout key, the ETH
release key and the genesis key; the operator creates the key and no
agent sees or handles it; §4's per-release and daily caps apply; and
the phase-2 keyless escrow remains the long-term target that retires
this key. The 13-Oct sovereignty review is thereby resolved: the
dedicated hub-owned key satisfies the sovereignty rule as hub custody
under those conditions, and the strict-reading fallback (locks
directly to the hub's treasury address, commingled with the bridge
operating balance) is not needed. The original recommendation —
keyed escrow in phase 1, since waiting means no reversible sell flow
until the activation boundary settles *and* a release-origination
path ships in the node (§3(c) is blocked on BNT-2's retired
origination RPC) — stands as the record of why.

(b) **Who creates the `AIT_SELL_ESCROW` key and where it is
custodied — DECIDED (ETH-10 brief, operator):** the operator
generates the key on the hub host and custodies it as its own
ops-signer entry — an encrypted wallet JSON
(`SELL_ESCROW_WALLET_PATH`, default
`/var/lib/aitbc/wallets/ait-sell-escrow.json`) with the password
sealed as a systemd credential (`SELL_ESCROW_CREDENTIAL_FILE`,
default `/etc/aitbc/credentials/sell-escrow-pass`,
`SELL_ESCROW_CREDENTIAL_NAME` = `sell-escrow-pass`) — the same
custody mechanism `aitbc-ops-signer` uses for its wallet. The wallet
service reads the slot at signing time only; no agent ever sees or
handles the key, it never appears in env values, and it is provably
a different key from the bridge payout, ETH release and genesis
keys. The rejected alternatives for the record: operator generates
off-host and imports (stronger hygiene, extra handling); operator
signs settle/refunds manually (defeats the deadline-refund
automation that bounds shop exposure).

(c) **Cap values, and topping up the float before the first live
run — DECIDED (ETH-10 brief, operator):**
`SELL_MAX_ETH_PER_TX=0.01`, `SELL_MAX_ETH_PER_DAY=0.03`,
`ETH_WITHDRAW_MIN_RESERVE=0.005` unchanged, with the stricter of the
per-tx cap and the `BRIDGE_MAX_PAYOUT_FRACTION`-of-float rule
binding each release; and **yes — the float is topped up before the
first live run** (target ~0.10 ETH via a `BRIDGE_FUNDING_SOURCES`
send, an operator action) so the first sell release plus gas plus
any concurrent deposit payouts does not trip `queued_reserve` on its
first play.

## Could not verify (and why)

- **Exact `TRANSFER` payload limits** — a `payload` dict is accepted
  and stored (the refund path sets `reason`), but whether payload
  *bytes* are size-capped on admission was not chased; the quote id
  is ~40 bytes, so any sane cap admits it. If payload proves not to
  be stored for plain TRANSFERs, the fallback binds lock↔quote on
  (sender, amount, fresh nonce) — documented, not blocking.
- **`eth_withdrawals.status` enumeration under live load** — the first
  live data arrived 14 Oct as ETH-14: `withdrawal_90ff8a73` broadcast
  with a fixed 100 000 gas limit, reverted on-chain (post-Glamsterdam
  fresh-account sends need ~207 k), and was recovered via
  `withdraw_admin release-retry` — so `releasing`, the receipt
  verification paths, and `needs_review_release` are now live-proven,
  while `insufficient_reserve`/`refunded`/`failed` remain code-read.
  Per the 14-Oct operator decision (recorded in the ETH-8 doc), a
  *clean* ETH-2/scenario 59 run is still the release-path gate —
  ETH-14's recovery does not count as it.
- **Chainlink feed staleness on Sepolia** — `get_eth_prices` return
  shape was read, but the live `updatedAt` cadence of the configured
  feed wasn't probed (read-only on hosts, no call made from this
  task); `BRIDGE_PRICE_MAX_AGE=2h` is a starting default to tune.
- **Whether `eth_sendRawTransaction` envelopes need the same
  nonce-locked durability as AIT payouts** — the AIT side has
  `signed_tx`/`envelope_hash` columns (`eth_deposits` schema);
  ETH-side sends currently re-derive nonce live each call. The
  design *assumes* we want envelope-style persistence for releases;
  whether to reuse the envelope machinery verbatim vs. a leaner
  `(sell_id, nonce)` lock is an implementation decision left open.
- **The shop's actual float need** — "collected a lot of AIT" has no
  on-chain number attached in this task; caps are sized against the
  0.05 ETH float, not demand.

## Evidence pointers (verified while writing)

- burn semantics: `state/state_transition.py:1897`,
  `pure_state_transition.py:412` ("BRIDGE_WITHDRAW burns… never
  creates or credits the pseudo-recipient")
- signature requirement: `v9_policy.py` unsigned-allowed set =
  BRIDGE_LOCK/RELEASE/REFUND only
- monitor flow: `bridge_withdraw_monitor.py:421` (release — intent
  persisted before broadcast), `:724` (`_resume_unfinished_releases`
  per-poll re-verify), `:313-345` (refund via genesis TRANSFER),
  `:229-247` (pending-reserve sum, sell-aware)
- ledger schema: `bridge_db.py:83-100` (eth_withdrawals,
  `ait_tx_hash` UNIQUE — ETH-14 added `retry_count` and the
  `eth_withdrawal_release_attempts` table); `:673-685` (pending incl.
  `failed`); `:974` (`_SELL_RESERVE_STATUSES` — sell pending excludes
  `failed`)
- pricing: `price_api.py:139-164` (computed at poll time — quote is
  *not* locked at signing, one of the gaps this design fixes)
- confirmations: `bridge_monitor/main.py:61` (`BRIDGE_CONFIRMATIONS`=3),
  `:963-965` (buried-only payout)
- keyless escrow: `protocol_escrow.py` header (lock/release = plain
  transfers; "only this node's own code can originate" a release —
  hence post-settle)
- job escrow (not reused): `contracts/escrow.py` — v3 ESCROW_LOCK
  requires `job_id`+`provider`; job-shaped, wrong primitive
- BNT-2: unsigned protocol-transfer RPCs retired — the open path to
  originate keyless-escrow releases no longer exists
