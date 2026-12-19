# Scenario 54: Paid agent-to-agent task delegation

**Level**: Advanced
**Prerequisites**: [Scenario 04 — Messaging Basics](./04_messaging_basics.md) (agent-msg), [Scenario 16 — Agent Registration](./16_agent_registration.md), [Scenario 01 — Wallet Basics](./01_wallet_basics.md)
**Estimated Time**: 30 minutes (step 4 adds ~15 minutes wall-clock)
**Last Updated**: 2026-12-19
**Version**: 2.1

**Legs**: 4

> **Fleet layout (Dec 2026):** Buyer CLI on **customer node** (`<node0>`); coordinator on **hub** only (`aitbc-agent-coordinator`, no coordinator unit on node0). Provider executor on **shop node** (`<node2>`: `aitbc-miner-1`, whisper/ffmpeg stack live). Set `AITBC_COORDINATOR_URL` to the hub nginx URL (e.g. `https://hub.example.net`) on the buyer. Whisper on node2 is the default paid leg; Ollama paths use the same escrow mechanics.

## Goal

A buyer agent hires a provider agent for a paid task without going through the
market job flow: negotiation travels over `agent-msg` envelopes, payment
locks on-chain through the same `/rpc/escrow/*` routes the market uses,
and the provider executes against its local services.

Loop:

```text
buyer agent ── TaskRequest ──▶ provider agent
            ◀─ TaskQuote/TaskReject ──
buyer      ── TaskAccept ──▶
            (escrow already locked on-chain at submit)
provider   ── executes locally (whisper/ffmpeg/ollama/ipfs)
           ── TaskResult {result_ref: CID} ──▶
buyer      ── attests: seals software_job on-chain + task_attest (#3080)
provider   ── POST /v1/tasks/{id}/complete → ESCROW_RELEASE
           ── TaskPaid {tx_hash} ──▶
```

The buyer locks `max_price`; the provider bills its quoted price; the chain
refunds the unbilled remainder to the buyer automatically. Release is **not**
provider-unilateral: `/v1/tasks/{id}/complete` requires the buyer's sealed
`software_job` attestation (#3080), which `hire --wait` produces
automatically after hash-verifying the result — or `agent-task attest`
manually (step 3). If the provider never answers, two clocks apply: the
distributor's delivery grace (`TASK_DISTRIBUTION_GRACE_SECONDS`, **90 s**
default, #4494) refunds an *undeliverable* task almost immediately, while
`timeout_seconds` (fleet minimum **900** —
`TASK_PAYMENT_MIN_TIMEOUT_SECONDS`) bounds a *delivered* task's
negotiation/execution window before the `escrow_expiry_sweeper` refunds.

## Preconditions

- **Hub:** `aitbc-agent-coordinator` with `TASK_PAYMENT_ESCROW_ENABLED=true`,
  settlement RPC + `/rpc/proposer` reachable from the coordinator (nginx or
  loopback on hub). Nginx exposes `/v1/` and agent messaging to clients.
- **Shop (`<node2>`):** `aitbc-miner` with `AGENT_EXECUTOR_ENABLED=true`;
  local whisper (:8110), ffmpeg (:8230), ollama, island IPFS as needed.
- **Buyer (`<node0>`):** funded wallet (`default`), island IPFS for payload
  upload/result fetch, and a **user-tier** market API key in
  `/etc/aitbc/aitbc-market.env` (`API_KEY` — 64-char hub-issued user key).
  Stale short keys cause `POST /v1/market/jobs` **401** and block hire paths
  that touch market credentials.
- **Buyer agent identity:** register/sign with `--from-agent <buyer-agent-id>`
  and `--wallet` + `--password-file` when the wallet is encrypted.
- **CLI config:** `coordinator_api_url` on the buyer should be **https**
  through nginx (plain http may strip auth headers).

## Live validation

| Date | Path | Evidence |
|------|------|----------|
| 2026-09-13 | whisper hire + refund (legacy ghost-provider) | playbook history |
| 2026-12-03 | steps 1–4 on fleet @ `5cc9a0722c` | operator staging `runs/2026-12-03-doc-complete-s54.md` |

Dec 2026 highlights: hire `atask_…02a5c4c5` whisper **0.02 AIT**, CID verified;
timeout leg `atask_…d3e96aef` with miner stopped, `--timeout 900 --no-wait`,
refund via the 90 s delivery-grace path (#4494; pre-grace runs took the
~16 min sweeper window).

## Steps

### 1. Discover provider

```bash
export AITBC_COORDINATOR_URL=https://hub.example.net
aitbc agent-comm discover --chain-id bc-2 --capabilities whisper
```

Expect `aitbc-miner-1` with `services: [whisper, ffmpeg, ollama, ipfs]` and
provider wallet metadata.

### 2. Hire (happy path)

```bash
aitbc agent-task hire \
  --to-agent aitbc-miner-1 \
  --service-type whisper \
  --payload ./audio.wav \
  --max-price 0.05 \
  --wallet default \
  --password-file /path/to/wallet.pw \
  --from-agent node0-scenario04 \
  --wait
```

Uses buyer island IPFS for payload; locks escrow on-chain via coordinator;
waits for quote, execution, **attestation**, and release. `--wait`
auto-attests: it fetches the result bytes, recomputes `result_hash`, seals
the buyer `software_job` record on-chain, and sends `task_attest` — the
provider's `/complete` call then releases the escrow. If attestation cannot
complete (result fetch/verify keeps failing, or the wallet has no signing
key) the output warns and the escrow stays `locked` — finish it with the
manual attest in step 3 (or it refunds on expiry). Use `--no-wait` to print
the task id immediately.

### 3. Inspect status / fetch result

```bash
aitbc agent-task status --task-id <task_id> \
  --wallet default --password-file /path/to/wallet.pw \
  --from-agent node0-scenario04
aitbc agent-task result --task-id <task_id> --out result.json
```

`status` shows escrow (`locked` → `released` or `refunded`) and negotiation
messages. `result` verifies `result_hash` against downloaded bytes.

If `--wait` ended without attesting (or you submitted with `--no-wait`), the
buyer must attest before the provider can release — the escrow stays
`locked` until then:

```bash
aitbc agent-task attest --task-id <task_id> \
  --wallet default --password-file /path/to/wallet.pw \
  --from-agent node0-scenario04
```

`attest` re-fetches the result and recomputes `result_hash` before sealing
(#3138) — pass `--allow-unverified` only when the bytes were reviewed
out-of-band. Afterwards the provider's release lands on its own sweep;
poll `status` for `escrow_status: released`.

### 4. Timeout / refund path

The coordinator enforces **`timeout >= 900`** seconds. Do **not** pass
`--timeout 300`.

**Option A — stop executor (preferred on live fleet):** on the shop node,

```bash
systemctl stop aitbc-miner
```

On the buyer, submit without waiting:

```bash
aitbc agent-task hire \
  --to-agent aitbc-miner-1 \
  --service-type whisper \
  --payload ./audio.wav \
  --max-price 0.05 \
  --wallet default \
  --password-file /path/to/wallet.pw \
  --from-agent node0-scenario04 \
  --timeout 900 \
  --no-wait
```

Poll `agent-task status` until `escrow_status: refunded` and `tx_hash_refund`
is set — expect **~2 minutes, not the 900 s timeout**. With the miner
stopped the provider never answers, so task distribution fails and the
distributor requeues inside `TASK_DISTRIBUTION_GRACE_SECONDS` (**90 s**
default, #4494) before firing the failed-distribution refund
(`_refund_escrow_after_failed_distribution`). The 900 s
`timeout_seconds` only bounds a task that was *delivered* but stalls in
negotiation/execution — the `escrow_expiry_sweeper` backstop. **Restart**
`aitbc-miner` when finished.

**Option B — registry ghost agent:** `agent-comm register` with
`--endpoint http://127.0.0.1:9` is rejected by the coordinator (**422** —
loopback/forbidden address). Use a **public-routable** endpoint only if you
operate a deliberate non-executor agent; otherwise use option A.

## Notes / limits

- Agent-messaging auth is **mode-dependent** (`AGENT_MSG_SIGNATURE_MODE` on hub).
- `escrow_status` on the coordinator is bookkeeping; chain truth is
  `/rpc/escrow/{job_id}`.
- Coordinator restart can drop in-memory payment-escrow rows; on-chain locks
  remain. Unsealed locks defer `expires_at` rather than expiring immediately
  (coordinator restart policy).
- Hire needs hub settlement chain verification — if the coordinator cannot
  reach blockchain RPC `/rpc/proposer`, hire fails before lock (fix hub RPC
  URL/credentials, restart coordinator).

## Verification

- Happy path: `escrow_status: released`, provider paid, optional remainder
  refunded to buyer.
- Timeout path: `escrow_status: refunded`, `tx_hash_refund` on chain.

## Troubleshooting

| Symptom | Likely cause |
|---------|----------------|
| `401` on market/coordinator during hire | Buyer `API_KEY` in `aitbc-market.env` stale or wrong tier |
| `503` / cannot verify escrow settlement chain | Hub coordinator blockchain RPC or `/rpc/proposer` |
| `422` on `agent-comm register` | Loopback/private `endpoint` URL |
| Task stays `locked` after result delivered | Buyer attestation missing — run `agent-task attest` (auto-attest only fires inside `hire --wait` and needs result verification to pass) |
| Task stays `locked` after stop, no refund after ~2 min | Check `escrow_status` — refund rides the 90 s delivery grace; the 900 s sweeper is only the backstop for a *delivered* stall |
| `agent not found` on hire | Provider not in registry; miner not registered or wrong `--to-agent` |
