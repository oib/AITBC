# reputation

Reputation system — scoring, history, and reputation services.

## Domain Models

- None (stub)

## Routes

- GET /profile/{agent_id}
- POST /profile/{agent_id}
- POST /feedback/{agent_id}
- GET /trust-score/{agent_id}
- GET /provider/{provider_key}/subscores
- GET /leaderboard
- GET /metrics
- GET /feedback/{agent_id}
- GET /events/{agent_id}
- PUT /profile/{agent_id}/specialization
- PUT /profile/{agent_id}/region
- GET /{agent_id}/cross-chain
- POST /{agent_id}/cross-chain/sync
- GET /cross-chain/leaderboard
- POST /cross-chain/events
- GET /cross-chain/analytics

## Services

- reputation_service.py
- reputation_engine.py
- reputation_derivation.py

## Measurable provider subscores (#3135, REP-DERIVE-1)

`GET /v1/reputation/provider/{provider_key}/subscores` derives five
subscores (0–100, each with `samples` and `status: ok|insufficient_data`)
plus a `performance_score` composite from recorded ground truth only —
`Job`, `JobPayment`, `Miner` and `GPURegistry` rows. It is deliberately
separate from the legacy `trust_score` composite and does not feed it.
Full derivation notes live in the
`reputation_derivation.py` module docstring; the short version:

- **Provider key**: a wallet address *or* a miner/agent id. Resolution
  expands over the G2 binding (`Miner.capabilities.wallet_address`): a
  wallet key pulls in every miner declaring that payout wallet, a miner
  key pulls in its wallet, and jobs match on `assigned_miner_id` OR
  `provider_address` (case-insensitive on the 0x form). `resolved_miner_ids`
  / `resolved_wallet_addresses` in the response echo the cluster found.
- **success_rate** = `COMPLETED / (COMPLETED+FAILED+EXPIRED)` over terminal
  jobs. QUEUED/RUNNING are not outcomes; CANCELED is a client abort.
- **settlement_rate** = `released / terminal` over `JobPayment` rows joined
  via `Job.payment_id`. Terminal = `released`/`refunded`/`settlement_failed`;
  in-flight (`pending`/`escrowed`/`confirmed`/`pending_acceptance`/`disputed`)
  and pre-escrow failures (`failed`/`skipped`) are excluded from both sides,
  as are jobs with no `payment_id`.
- **exec_time** = mean `completed_at - started_at` over COMPLETED jobs with
  both timestamps, `gpu_compute` rentals excluded (their wall-clock is the
  purchased window). No per-job ETA exists, so the average is banded:
  ≤60 s→100, ≤300→80, ≤900 (job TTL)→60, ≤1800→40, ≤3600 (rental cap)→20,
  else 5.
- **uptime** = measured availability when history exists, point-in-time
  otherwise (REP-UPTIME-1). `MinerUptimeSampler` (on by default; env
  `COORDINATOR_UPTIME_SAMPLER_ENABLED`, `..._INTERVAL_SECONDS` default 60,
  `..._RETENTION_DAYS` default 30) records one `MinerUptimeSample` per miner
  per bucket on the dispatch "online" bar (`ONLINE` + heartbeat <
  `COORDINATOR_MINER_HEARTBEAT_CUTOFF_SECONDS`, default 300 s). A miner with
  ≥30 samples in the trailing 24 h scores `100 × online/total`; miners below
  the gate keep the snapshot bands (fresh→100, ≤900 s→70, ≤3600 s→40,
  staler/missing→15, non-ONLINE→10). Best-of across resolved miners either
  way; `detail.point_in_time` is true only when no miner had enough samples.
- **verified_hw** = `GPURegistry` listings linked to the provider's miners:
  100 when any listing carries an on-chain `resource_id`, 60 for unbound
  (self-declared) listings, `insufficient_data` when none exist. Registry
  presence is not hardware attestation.
- **MIN_SAMPLES = 10** gates the three event-derived subscores
  (success_rate, settlement_rate, exec_time). uptime has its own per-miner
  30-sample history gate and verified_hw is a single-observation signal —
  both report whenever their evidence exists.
- **performance_score** = weighted mean of `ok` subscores
  (success .40, settlement .25, exec_time .20, uptime .10, verified_hw .05,
  renormalized); `null` when nothing is measurable.

Public website surfaces read this endpoint (#3135 REP-SERVE-1):
`website/marketplace.js` provider badges (with the legacy explorer
activity count kept only as a fetch-failure fallback) and
`website/agents.js` agent profiles/directory cards.
