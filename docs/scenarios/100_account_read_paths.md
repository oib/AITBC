# Account Read Paths

**Level**: Beginner (read-only; no funds, no signing)
**Status**: draft playbook — replayed 21 Dec 2026 on bc-2 (node0), seal pending (Refs #4970)
**Prerequisites**: RPC reachable at `8202` on the replay host; any known address (a funded one is only needed for leg 5)
**Estimated Time**: 10 minutes
**Last Updated**: 2026-12-21
**Version**: 0.1 (draft)

**Legs**: 14

**Gap addressed**: `aitbc account get` and `aitbc account list` (keyset pagination, `--chain-id`) had no dedicated play (#4968).

## Navigation Path

[Documentation Home](../README.md) > [Agent Scenarios](./README.md) > *You are here*

---

## Scenario Overview

`account get` returns one account (balance, nonce, chain); `account list` returns one
keyset page of accounts at a time. This play covers the happy reads, pagination
(`--limit`, `--offset`, `--cursor`, `--all`), `--chain-id`, and the **must refuse**
legs per the [negative-path convention](./README.md#must-refuse-negative-path-convention).
Everything is read-only: no wallet, no password, no AIT spent.

## Step-by-Step Workflow

Run on a node with the CLI (the fleet replay used node0 over ssh). Leave a few seconds
between calls: the account RPC is rate limited and a burst returns HTTP 429
(`Rate limit exceeded`, exit 2).

### Step 1: Default page

```bash
aitbc account list
```

**Expected:** exit 0; header `showing 100 of <N> accounts (use --all or --cursor <next_cursor> for more)`; chain `bc-2`. On the 21 Dec replay N was 273.

### Step 2: Small page, JSON

```bash
aitbc --output json account list --limit 2
```

**Expected:** two accounts, `total_accounts` = N, a non-null `next_cursor` (an account address). JSON carries balances in units, the table in AIT.

### Step 3: Next page by cursor

Pass the previous `next_cursor` to `--cursor`.

```bash
aitbc --output json account list --limit 2 --cursor <next_cursor>
```

**Expected:** two different accounts that sort after the first page; no overlap. (Replay: `…000001, …0000D9` then `…650624, …82EE31`.)

### Step 4: `--all`

```bash
aitbc --output json account list --all
```

**Expected:** every account in one document: `len(accounts)` = `total_accounts` = N, all addresses unique, `pages` shows how many requests were made, `next_cursor` null. (Replay: 273 / 273 unique.)

### Step 5: Get one account

```bash
aitbc account get --address <funded_addr>
```

**Expected:** exit 0; address, balance in AIT, nonce, `chain_id bc-2`.

### Step 6: `--chain-id`

```bash
aitbc account get --address <funded_addr> --chain-id bc-2
aitbc account list --limit 2 --chain-id bc-2
```

**Expected:** same result as without the flag on a single-chain node.

### Step 7: Malformed address (must refuse)

```bash
aitbc account get --address 0x1234
```

**Expected:** exit 4, `Invalid address: 0x1234`; no request reaches the node.

### Step 8: Unknown account (must refuse)

```bash
aitbc account get --address 0x000000000000000000000000000000000000dEaD
```

**Expected:** exit 2, `404 … Account not found`. An unfunded address is an error, not a zero balance.

### Step 9: Invalid cursor (must refuse)

```bash
aitbc account list --cursor "bad cursor"
```

**Expected:** exit 2, `400 … invalid cursor (want an account address from a previous next_cursor)`.

> The server rejects a cursor only when it contains whitespace or `|` or is over 256
> characters. A plain string such as `not-a-cursor` is a syntactically valid keyset
> position: it sorts after every address, so the call returns exit 0 with
> `showing 0 of N accounts` and an empty list. That is by design, not a refusal.

### Step 10: Unreachable node (must refuse)

```bash
aitbc account get --address <funded_addr> --rpc-url http://127.0.0.1:1
```

**Expected:** exit 2, `Network error … Retry attempts exhausted … Connection refused`.

### Step 11: Unknown chain (must refuse)

```bash
aitbc account get --address <funded_addr> --chain-id no-such-chain
```

**Expected:** exit 2, `400 … Unsupported chain_id: no-such-chain`.

### Step 12: `--limit 0` (clamped)

```bash
aitbc account list --limit 0
```

**Expected:** exit 0 with **one** account: the server clamps the limit to a minimum of 1 instead of refusing. Record as observed behaviour.

### Step 13: Oversized `--limit` (capped)

```bash
aitbc account list --limit 99999
```

**Expected:** exit 0; the server caps the page at 500 (`--help` says so); no error.

### Step 14: `--offset`

```bash
aitbc --output json account list --limit 2 --offset 1
```

**Expected:** the page starts one row later: `…0000D9, …650624`, `offset` echoed as 1.

## Coverage table

| Leg | Command | Class | exit | state change |
|---|---|---|---|---|
| 1 | `list` | read | 0 | no |
| 2 | `list --limit 2` | read | 0 | no |
| 3 | `list --cursor` | pagination | 0 | no |
| 4 | `list --all` | pagination | 0 | no |
| 5 | `get` | read | 0 | no |
| 6 | `--chain-id bc-2` | multichain | 0 | no |
| 7 | `get` malformed | validation | 4 | no |
| 8 | `get` unknown account | server gate | 2 | no |
| 9 | `list --cursor "bad cursor"` | server gate | 2 | no |
| 10 | `--rpc-url` unreachable | transport | 2 | no |
| 11 | `--chain-id` unknown | server gate | 2 | no |
| 12 | `--limit 0` | clamp | 0 | no |
| 13 | `--limit 99999` | cap | 0 | no |
| 14 | `--offset 1` | pagination | 0 | no |

## See Also

- [README — Must refuse convention](./README.md#must-refuse-negative-path-convention)
- Scenario [01](./01_wallet_basics.md) — wallet and balance basics

---

*Draft: replayed on bc-2 via node0 on 21 Dec 2026 (height ~65.7k, 273 accounts); evidence in the player lane's `scenarios/evidence/100/`. Not frozen until sealed.*
