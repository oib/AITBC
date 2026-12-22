# Market Offers and Price Discovery

> **Historical record — ignore for navigation.** Frozen scenario (September 2026).
> Live market playbooks:
> [scenario 09](../../scenarios/09_gpu_listing.md),
> [scenario 34](../../scenarios/34_hub_customer_node_e2e.md),
> [Market CLI tools](../../apps/market/CLI_TOOLS.md).
> Body below kept for deep links; it does not track CLI or fleet changes after the
> archive cut.

**Level**: Beginner (archived)
**Prerequisites**: Scenario 02 Transaction Sending, Scenario 07 AI Job Submission
**Estimated Time**: 20 minutes
**Last Updated**: 2026-12-22 (archive tombstone; scenario body September 2026)
**Version**: 2.1 (archived)

This file was *Market Bidding* against a removed chain-sale `aitbc market`
subcommand set. It was rewritten for compute-service offers; the filename is
unchanged so existing archive-internal links keep working.

## Navigation Path *(archived)*

[Documentation Home](../../README.md) > [Live scenarios](../../scenarios/README.md) > *this archive copy*

---

> **Renamed (September 2026).** The live surface is `aitbc market` for **compute
> services**, not chains. See the live playbooks in the banner above.

## See Also

- **Previous Scenario**: [AI Job Submission](../../scenarios/07_ai_job_submission.md)
- **Next Scenario**: [GPU Listing](../../scenarios/09_gpu_listing.md)
- **End-to-end paid flow**: [Hub ↔ Customer Node E2E](../../scenarios/34_hub_customer_node_e2e.md)
- **Feature Documentation**: [Market CLI Tools](../../apps/market/CLI_TOOLS.md)

---

## Scenario Overview

This scenario covers the buyer's half of the AITBC market: how offers reach the
network, how to discover and rank them by price and reputation, how to cap what you
are willing to pay, and how to settle and rate the result.

### Use Case

A shop miner with a GPU publishes what it can sell — Ollama inference, Whisper
transcription, FFmpeg transcoding, Hermes agent runs, IPFS hosting. A buyer agent has
to decide *which* of those offers to spend on. That decision is the whole scenario:
list, rank, cap, run, rate.

### A note on "bidding"

The scenario title promised a competitive auction. **The live system does not have
one.** Nothing in the codebase emits a buyer-side bid transaction: the string `bid`
survives only as an accepted `action` value in `aitbc market list`'s blockchain
fallback filter, and no command produces such a payload. There is no bid book, no
clearing round, and no `aitbc market bid`.

What exists instead is one-sided price discovery plus a buyer price cap:

- **Providers post asks.** `aitbc market offer` writes a `software_offer` transaction
  with a price and a unit.
- **Buyers rank the asks.** `aitbc market list --sort` and `aitbc market match` order
  them by reputation, price, or availability.
- **Buyers cap what they will pay.** `aitbc market gpu quote --max-ait` is the only
  buyer-supplied number that can refuse a price — it bounds an operator-signed energy
  quote for a fixed-duration GPU rental.

Treat this document as describing that mechanism. If a real auction lands later, it
belongs in a new scenario rather than in this one's history.

### What You'll Learn

- How offers get published and what a published offer carries
- How to discover offers and rank them by reputation or price
- How to read `aitbc market match` price discovery
- How to cap your spend on a GPU rental with a signed quote
- How to pay for a service, settle escrow, and rate the provider

---

## Prerequisites

### Knowledge Required

- Scenario 02 (Transaction Sending) — purchases settle as on-chain transactions
- Scenario 07 (AI Job Submission) — coordinator-mediated job flow

### Tools Required

- AITBC CLI (`aitbc`) installed and on `$PATH`
- A funded wallet (market prices are quoted in **AIT**, not ETH)
- Network reach to the hub, which fronts the market service

### Setup Required

- A configured `hub_discovery_url`; `aitbc market list` queries `https://<hub>/v1/market/offer`
  and falls back to the blockchain RPC if that service is unreachable
- A wallet selected via the group-level options: `aitbc market --wallet <name> --password-file <path> <command>`

---

## Step-by-Step Workflow

### Step 1: See what is on offer

```bash
aitbc market list
```

**Expected output** (one entry per active offer; addresses and endpoints elided here):

```json
[
  {
    "Offer ID": "sw_offer_20260914195725_84ec042f",
    "Plugin ID": "ollama-llama3.2-3b",
    "Service Type": "ollama",
    "Model": "llama3.2:3b",
    "Price": "0.00100000 per_1k_tokens",
    "Provider": "<provider-address>",
    "Node ID": "<provider-node-id>",
    "GPU": "NVIDIA GeForce RTX 4060 Ti (0)",
    "Memory (GB)": 15,
    "Disk Quota (MB)": "N/A",
    "Endpoint": "<provider-endpoint>",
    "Status": "active",
    "Rating": "5.0 (2 reviews)"
  }
]
```

> **`--format table` does not produce a table.** Every `--format` / `--output` choice
> renders structured data as JSON: `output()` in `cli/aitbc_cli/utils/output.py` has a
> single branch for non-string values, marked `# Table format — just JSON for now`.
> Only `json` is honest about what you get; `table`, `yaml`, and `csv` are accepted and
> ignored. Parse the JSON rather than expecting columns.

> **`Circuit breaker opened after 5 failures`** may precede the output. That is the
> reputation enrichment giving up on the coordinator, not a failure of the listing —
> affected offers simply fall back to their average rating.

### Step 2: Rank the offers

Sorting is the buyer's substitute for an auction. `--sort` is applied server-side
against live reputation data before the list is printed.

```bash
# Cheapest first
aitbc market list --sort price

# Best-rated first, price breaking ties — the default ordering
aitbc market list --sort reputation

# Active offers with spare capacity first
aitbc market list --sort availability

# Narrow to one service type or one provider
aitbc market list --service-type whisper
aitbc market list --provider <provider-address>

# Only your own published offers
aitbc market list --mine
```

The `Rating` field shows `N.NN trust` when the coordinator returned a trust score, and
falls back to `N.N (K reviews)` from the market service otherwise.

### Step 3: Read the price-discovery view

`aitbc market match` joins GPU-backed offers to the hardware behind them, which is the
view to use when the GPU matters as much as the price.

```bash
aitbc market match
```

**Expected output:**

```
GPU Market Matches
+-----------+----------------+------------------------------------+---------------+-------------------------------+
| Service   | Model          | GPU                                | Memory (GB)   | Price                         |
+===========+================+====================================+===============+===============================+
| ffmpeg    | h264-transcode | NVIDIA GeForce RTX 4060 Ti [GPU 0] | 15            | 0.005 AIT/per_processing_hour |
| whisper   | base           | NVIDIA GeForce RTX 4060 Ti [GPU 0] | 15            | 0.02 AIT/per_audio_min        |
| hermes    | default        | NVIDIA GeForce RTX 4060 Ti [GPU 0] | 15            | 0.1 AIT/per_minute            |
| ollama    | llama3.2:3b    | NVIDIA GeForce RTX 4060 Ti [GPU 0] | 15            | 0.001 AIT/per_1k_tokens       |
| ipfs      | ipfs-host      | N/A (IPFS) [GPU N/A]               | N/A           | 0.01 AIT/per_day              |
+-----------+----------------+------------------------------------+---------------+-------------------------------+
Total: 5 offer(s)
```

> Until 2026-09-15 this view also listed settled jobs. `GPU_MARKET` carries
> both listings and settlements, and the endpoint selected on the transaction type
> alone, so those rows came back with an empty service and `0 AIT` and the footer
> counted them — `Total: 8 offer(s)` where five were purchasable. Both the node and
> the CLI now filter on the payload action, so a node still running the old code
> does not put phantom rows back in the total.

### Step 3b: See who is selling, not what is for sale

`aitbc market match` and `aitbc market list` are per-offer views. When the question
is which provider to buy from, `aitbc market providers` collapses the same
population to one row per seller.

```bash
aitbc market providers
```

**Expected output:**

```
Market Providers
=====================
+---------------------+---------------------+---------------------------------------+----------+----------+-----------------+
| Provider            | Node ID             | Services                              |   Offers |   Active | Rating          |
+=====================+=====================+=======================================+==========+==========+=================+
| <provider-address>  | <provider-node-id>  | ffmpeg, hermes, ipfs, ollama, whisper |        5 |        5 | 5.0 (4 reviews) |
| <miner-id>          | <miner-id>          | gpu_market                       |        1 |        1 | unrated         |
| <miner-id>          | <miner-id>          | gpu_market                       |        5 |        5 | unrated         |
+---------------------+---------------------+---------------------------------------+----------+----------+-----------------+
Total: 3 provider(s), 11 offer(s)
```

The `GPU` and `Endpoint` columns are omitted above for width; the command prints them.
`Rating` prefers the coordinator trust score and falls back to the market star
average weighted by review count, so one 5-star listing cannot outvote a well-reviewed
one. `Active` counts only offers whose status is live — a provider with `5` offers and
`1` active has disabled the rest.

This command was a stub until 2026-09-15: it printed
`GPU provider query via P2P network to be implemented` and sent you to
`aitbc gpu list`, which lists locally registered GPUs rather than market sellers.

### Step 4: Cap your spend on a GPU rental

For fixed-duration GPU rentals, `--max-ait` is the buyer's price limit: the operator
signs a quote only if the energy-floor price fits under your cap.

```bash
aitbc market gpu quote \
  --gpu-id <gpu-registry-id> \
  --buyer-id <buyer-client-id> \
  --duration-hours 2 \
  --gpu-count 1 \
  --max-ait 5.0 \
  --settlement native
```

The quote is signed by the operator and carries an energy floor, so a provider cannot
quote below cost and you cannot be charged above your cap. Redeem it with
`aitbc market gpu buy`, then `status`, `release`, or `refund`.

### Step 5: Pay for a service offer

Per-use software offers are paid with metered escrow. Each service has a typed command
that knows its own parameters:

```bash
# Inference
aitbc market run --offer-id-or-plugin-id <offer-id> --prompt 'Summarise this paragraph'

# Transcription
aitbc market transcribe --offer-id-or-plugin-id <offer-id> --audio-file interview.mp3

# Transcoding
aitbc market process --offer-id-or-plugin-id <offer-id> --input-file clip.mov --codec h264

# One-shot agent run
aitbc market hermes --offer-id-or-plugin-id <offer-id> --prompt 'check the chain height' --max-time 60
```

Escrow locks at submission and releases on completion. The full paid round trip —
escrow lock, completion, explicit acceptance, on-chain settlement — is walked through
in [scenario 34](../../scenarios/34_hub_customer_node_e2e.md); it is not repeated here because it
moves real funds.

Add `--track` to create a coordinator job record, then follow it with
`aitbc market jobs` and `aitbc market cancel` if you need a refund.

### Step 6: Rate what you bought

Ratings are the only input to the reputation half of `--sort`, so this step is what
makes step 2 work for the next buyer.

```bash
aitbc market rate --service-id <offer-id> --rating 5 --comment 'fast, matched the quoted price'
aitbc market ratings --service-id <offer-id> --limit 20
```

---

## Code Example: choose an offer by price and reputation

```python
import json
import subprocess


def market(*args: str) -> list[dict]:
    """Run an aitbc market subcommand and parse its JSON output."""
    proc = subprocess.run(
        ["aitbc", "market", *args, "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
    )
    # The reputation enricher may print a circuit-breaker warning before the payload,
    # so start at the first '[' rather than assuming the stream is pure JSON.
    start = proc.stdout.index("[")
    return json.loads(proc.stdout[start:])


def cheapest_acceptable(service_type: str, max_price: float, min_rating: float = 4.0) -> dict | None:
    """Pick the cheapest active offer that clears a reputation floor.

    This is the whole of buyer-side price discovery in the current system: there is
    no bid to place, so choosing well is a client-side filter over the ask list.
    """
    offers = market("list", "--service-type", service_type, "--sort", "price")

    def price_of(offer: dict) -> float:
        return float(offer["Price"].split()[0])

    def rating_of(offer: dict) -> float:
        # "4.8 trust" or "5.0 (2 reviews)"; both lead with the number.
        return float(offer["Rating"].split()[0])

    for offer in offers:
        if offer.get("Status") != "active":
            continue
        if price_of(offer) > max_price:
            break  # sorted ascending, so nothing further can fit
        if rating_of(offer) >= min_rating:
            return offer
    return None


chosen = cheapest_acceptable("whisper", max_price=0.05)
if chosen:
    print(f"Using {chosen['Offer ID']} at {chosen['Price']}")
```

---


---

<!-- PLAY3 coverage extension: uncovered CLI leaves folded into this scenario (issue #438) -->

### Step 7: List ETH deposits

Shows recorded ETH deposits pending mint.

```bash
aitbc market exchange list-deposits --limit 10
```

### Step 8: Read the mint exchange price

Prints the current ETH→AIT mint rate.

```bash
aitbc market exchange price
```

### Step 9: Check mint service status

Reads the market exchange service status.

```bash
aitbc market exchange status
```

### Step 10: Check a GPU job escrow

Shows the escrow state of a GPU rental job.

```bash
aitbc market gpu status --job-id job-001
```

### Step 11: List service offers

Lists marketplace offers, optionally filtered by service type.

```bash
aitbc market offer-list --status active
```

### Step 12: Look up a payment

Reads the payment record for a job.

```bash
aitbc market payment --job-id job-001
```

### Step 13: Check an order status

Shows the lifecycle state of a market order.

```bash
aitbc market status --order-id ord-123
```

### Step 14: Create an escrow

Locks job funds in escrow until release or refund.

Cost: 36_000_000 units (1 AIT at UNITS_PER_AIT = 36_000_000) locked.

```bash
aitbc market escrow create --job-id job-001 --buyer 0xBuyer --provider 0xProvider --amount 36000000
```

### Step 15: Release an escrow

Pays the escrowed amount to the provider.

Cost: 0 units — releases already-locked funds.

```bash
aitbc market escrow release --job-id job-001
```

### Step 16: Deposit ETH for minting

Deposits ETH into the mint contract; the deposit is later minted as AIT.

Cost: 0.001 ETH = 1_000_000_000_000_000 wei.

```bash
aitbc market exchange deposit-eth --amount 0.001
```

### Step 17: Mint AIT from a deposit

Mints the AIT corresponding to a confirmed deposit.

Cost: 0 units — mints against the recorded deposit.

```bash
aitbc market exchange mint-ait --deposit-id dep-123
```

### Step 18: Withdraw ETH

Withdraws ETH from the exchange to an address.

Cost: 0.001 ETH = 1_000_000_000_000_000 wei.

```bash
aitbc market exchange withdraw-eth --amount 0.001 --address 0xRecipient
```

### Step 19: Refund a GPU job

Refunds the buyer on a failed GPU rental.

Cost: 0 units — funds return to the buyer.

```bash
aitbc market gpu refund --job-id job-001 --reason "provider offline" --yes
```

### Step 20: Release a GPU job escrow

Releases the GPU rental escrow to the provider.

Cost: 0 units — releases already-locked funds.

```bash
aitbc market gpu release --job-id job-001 --yes
```

### Step 21: Cancel open offers

Cancels one or more open marketplace offers.

Cost: 0 units — frees locked offer collateral.

```bash
aitbc market offer-cancel --order-ids ord-123
```

### Step 22: Disable an offer plugin

Disables a service-offer plugin on the shop node.

Cost: 0 units — local config only.

```bash
aitbc market offer-disable --plugin-id whisper
```

### Step 23: Sync ratings from a peer

Pulls marketplace ratings from a remote node into the local cache.

Cost: 0 units — sync only.

```bash
aitbc market sync-ratings --remote-url http://hub.example:8102
```

---

## Expected Outcomes

After completing this scenario, you should be able to:

- Explain why the market has asks and caps but no bids
- Discover active offers and rank them by price, reputation, or availability
- Read `aitbc market match` and tell purchasable rows from empty ones
- Bound a GPU rental with `--max-ait` and an operator-signed quote
- Pay for a service offer through metered escrow and rate the provider afterwards

---

## Validation

```bash
# Offers are reachable and at least one is active
aitbc market list --status active

# Price ordering is applied
aitbc market list --sort price

# GPU-backed offers resolve to real hardware
aitbc market match

# Your rating landed
aitbc market ratings --service-id <offer-id>
```

---

## Known Gaps

- **No buyer-side bid.** `bid` is an accepted action value in `market list`'s
  blockchain fallback and nothing writes it. Price is set entirely by providers.
- **`market list` truncates before it serializes.** The provider address and endpoint
  are shortened to `0x1234...`-style stubs for the table, and `--format json|csv|yaml`
  emit those same truncated values, so the machine-readable output of that one command
  is not round-trippable. `match` and `providers` are unaffected.

Closed 2026-09-15: `--format table|yaml|csv` rendered JSON for every command in the
CLI; `market providers` was a stub; `match` counted rows that carried no offer.

---

## Related Resources

- Source: `cli/aitbc_cli/commands/market/` (`offers.py`, `gpu.py`, `escrow.py`, `jobs.py`, `ratings.py`)
- Removed: `cli/aitbc_cli/commands/market_cmd.py` and the `aitbc market` group
- Vestigial: `cli/aitbc_cli/core/market.py` (`GlobalChainMarket`, `ChainType`) — still present, wired to nothing
- [Whisper offer walkthrough](../../apps/market/HOWTO_WHISPER_OFFER.md)
- [Next Scenario: GPU Listing](../../scenarios/09_gpu_listing.md)

---

*Last updated: 2026-12-22 (relative link fix: HOWTO_WHISPER_OFFER)*
*Version: 2.1*
