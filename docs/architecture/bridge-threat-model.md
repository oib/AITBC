# AITBC Bridge Threat Model

**Status**: Living document — **Last Updated**: 2026-12-22 (aligned with trusted-custodian + retired settlement #2385).
**Scope**: Cross-chain bridge attack surfaces: RPC proof verification, validator sets, Merkle proofs, finality, Sepolia custodian payouts, and historical HTLC settlement reads.
**Related**: [Bridge custodian model](../security/bridge-custodian.md) | [Bridge / cross-chain feature page](../features/2-bridge-cross-chain.md) | [Bridge RPC validation scenario](../scenarios/22_bridge_rpc_validation.md) | [General Threat Model](../security/threat-model.md)

> **Important — default operational model:** The bridge is deployed as a **trusted-custodian bridge** by default. `bridge_release_enabled`, `bridge_multisig_enabled`, and `bridge_require_merkle_proof` all default to `False`. The cryptographic verification layers listed below (multi-sig, Merkle proofs, block-header validation) are implemented and regression-tested, but they are only enforced when an operator explicitly enables the corresponding flags and supplies a validator set and source-chain block headers.

**On this page:** [Components](#1-bridge-components) · [Security layers](#2-security-layers-defense-in-depth) · [Attack vectors](#3-attack-vectors) · [HTLC settlement (historical)](#settlement--htlc-env-keys-historical--not-live-bridge-release-defaults) · [References](#9-references)

---

## 1. Bridge Components

| Component | Location | Attack Surface |
|-----------|----------|----------------|
| Bridge RPC endpoints | `rpc/bridge.py` | Unauthenticated HTTP (signature-verified per-request) |
| Proof verification path | `cross_chain/bridge.py:_validate_proof` | Accepts proofs from any caller; validates fields, signatures, Merkle proofs, finality |
| Validator set registry | `BridgeValidator` table + `ValidatorSetRegistry` | Validator registration, epoch rotation, grace period |
| Block header signatures | `BridgeBlockHeader.signature` + PoA signing | Block proposal, validation, canonical chain proof |
| Multi-sig aggregation | `aitbc/bridge/multisig.py` | Threshold signature collection + verification |
| Merkle proof verification | `state/merkle_patricia_trie.py:verify_proof` | Trie inclusion proof for lock events |
| Finality tracking | `BridgeBlockHeader.confirmation_count` + `_check_finality_for_transfer` | Confirmation counting, large-transfer finality gate |
| Release fence | `bridge_release_enabled` config | Gates confirm/release path (default: `False` — trusted-custodian mode) |
| HTLC settlement (retired) | `cross_chain/settlement.py` and retired RPC handlers | Historical escrow reads; no new settlement writes |
| Bridge enhanced (coordinator) | `coordinator-api/.../bridge_enhanced.py` | HTLC swap initiation, wallet adapter calls |
| Bridge payout monitor | `apps/bridge-monitor/` | Sepolia deposit watch, AIT payout signing/submission, ledger row lifecycle, operator admin commands |

## 2. Security Layers (Defense in Depth)

```
Layer 1:  Signature verification (v0.7.0) — secp256k1 signature on every lock/unlock/confirm
Layer 2:  Block anchoring (v0.7.0) — proofs reference a specific block height + hash
Layer 3:  Multi-sig threshold (v0.7.1) — M-of-N validators must sign proofs (gated by `bridge_multisig_enabled`)
Layer 4:  Block header signatures (v0.7.1) — proposers sign block headers (gated by `bridge_block_signature_required`)
Layer 5:  Validator set registry (v0.7.1) — only registered validators can sign
Layer 6:  Release fence (v0.5.16) — bridge_release_enabled gates the release path (default `False`)
Layer 7:  Merkle proof verification (v0.7.2) ✅ — proofs tied to verified on-chain state trie (gated by `bridge_require_merkle_proof`)
Layer 8:  Finality checks (v0.7.2) ✅ — large transfers require full finality (6+ confirmations)
Layer 9:  Validator set freshness (v0.7.2) ✅ — epoch grace period prevents stale-set attacks
Layer 10: Proposer validator-set membership (v0.7.2 audit fix) ✅ — recovered signer checked against registered set
Layer 11: Merkle proof enforcement flag (v0.7.2 audit fix) ✅ — bridge_require_merkle_proof rejects proofs without inclusion evidence
Layer 12: HTLC contract (v0.9.0 B4) ✅ — Python-native contract moves funds with hashlock + timelock
Layer 13: Proof chain (v0.9.0 B3) ✅ — tamper-evident proof chain (lock → verify → execute → release → settle)
```

### Proof signature semantics (#1325)

The validator/attestation signatures carried in a bridge proof are
signatures over the **sealed block header** — they certify "these
validators attested this header at this height/round", nothing more.
Attestation is a structural vote (proposal authorization), not an
execution verdict: attesters do not re-execute the block's transactions
(see `docs/blockchain/5_validator.md`). Execution validity is anchored
elsewhere: the issuing node only builds proofs for blocks committed in
its own chain (which passed the import-side state transition +
state-root comparison), and proof consumers verify Merkle inclusion
against the committed `bridge_state_root`. A consumer must not read the
signature set as "validators proved this block's execution" — read it as
"validators attested this sealed header, and the issuer committed it".

## 3. Attack Vectors

### 3.1 Forged Proof (No Actual Lock)

**Vector**: Attacker fabricates a lock proof with correct fields and a valid signature, without an actual lock transaction on the source chain.

**Mitigation (v0.7.1–v0.7.2)**: Multi-sig threshold (M-of-N) + Merkle proof verification. The proof must include a Merkle inclusion proof (`merkle_proof` + `lock_event`) verified against the block header's state root. When `bridge_require_merkle_proof=True`, proofs without inclusion evidence are rejected.

**Residual risk**: A colluding validator majority (≥M validators) who also control block production can still forge proofs with valid Merkle inclusion. Mitigation: multi-validator consensus (v0.7.5) distributes block production.

**Status**: ✅ Mitigated when the cryptographic flags are enabled. With default settings (`bridge_release_enabled=False`, `bridge_multisig_enabled=False`, `bridge_require_merkle_proof=False`) the bridge relies on the operator's release authorization and is effectively a trusted custodian. Bug #3 (proposer signature not checked against validator set) fixed in audit. Bug #4 (Merkle proof silently skipped) fixed with enforcement flag.

Live validation (2026-08-24): the flags were activated with a 2-of-2 bridge validator set, and real hub->island transfers were confirmed with Merkle inclusion proofs and block-header signatures. Missing Merkle proofs, insufficient signatures, and invalid confirmer/admin signatures were rejected. Two field defects were fixed during validation: `BlockHeaderRequest` missing `bridge_state_root` and `register_validator` not refreshing `registered_at`. The release fence was re-disabled after validation, so the default deployment remains trusted-custodian.

### 3.2 Signature Replay (Cross-Chain / Cross-Transfer)

**Vector**: Attacker reuses a valid proof on a different chain or for a different transfer.

**Mitigation**: `chain_id` is embedded in the proof and verified against the source chain. `_processed_proofs` set prevents replay of the same proof hash. Proof chain (`EscrowProofRecord`) persists proof hashes to DB, surviving node restarts.

**Residual risk**: `_processed_proofs` is in-memory for bridge transfers (not settlement). Settlement uses DB-persisted `EscrowProofRecord` with `previous_proof_hash` chaining.

**Status**: ✅ Mitigated for settlement. ⚠️ Bridge transfer replay protection is in-memory only.

### 3.3 Validator Key Compromise

**Vector**: Attacker steals a validator's private key.

**Mitigation**: M-of-N threshold — single key compromise is insufficient to forge a proof. Validator set rotation (epoch advancement) can remove compromised validators.

**Residual risk**: If ≥M validators are compromised simultaneously, the bridge is compromised. This is inherent to any M-of-N threshold system. Mitigation: keep M high enough (default 3-of-5) and rotate keys regularly.

**Status**: ✅ Mitigated. Risk is inherent to threshold systems.

### 3.4 Validator Set Rotation Attack

**Vector**: Attacker exploits the transition between validator set epochs — submitting a proof signed by the old set after the new set is active.

**Mitigation**: Epoch tracking in `ValidatorSetRegistry`. Old epoch sets are retained for a grace period (default 7200s) to allow in-flight transfers to complete. `_check_validator_set_freshness()` rejects proofs when the validator set is stale.

**Residual risk**: During the grace period, both old and new sets are valid. An attacker who compromised an old-set validator can still submit proofs during this window. Mitigation: keep grace period short.

**Status**: ✅ Mitigated.

### 3.5 Below-Threshold Attack

**Vector**: Attacker submits a proof with fewer than M signatures.

**Mitigation**: `check_threshold()` in `aitbc/bridge/multisig.py` verifies the signer count meets the threshold. Deduplication prevents counting the same signer twice.

**Status**: ✅ Fully mitigated.

### 3.6 Block Header Forgery

**Vector**: Attacker fabricates a block header (height + hash) to anchor a forged proof.

**Mitigation (v0.7.1–v0.7.2)**: Block header signatures verified via `_verify_block_header_signature()` using `validate_block_header()` from the shared SDK. The header's state root is checked against the proof's state root. Merkle proof verification ties the lock event to the state trie at that root.

**Residual risk**: A malicious proposer can sign a fabricated block, but the Merkle proof must be valid against the state root in that block. Without controlling the state trie, the attacker cannot produce a valid Merkle proof for a non-existent lock event.

**Status**: ✅ Mitigated. Block header signature + Merkle proof together prevent forgery.

### 3.7 Bridge RPC DoS

**Vector**: Attacker floods bridge RPC endpoints with requests.

**Mitigation**: Rate limiting (`@rate_limit` decorator on all bridge endpoints). Signature verification on lock/unlock/confirm prevents unauthenticated spam.

**Residual risk**: Rate limits can be bypassed with sufficient IP diversity. This is a general platform concern, not bridge-specific.

**Status**: ✅ Mitigated (standard DoS protections).

### 3.8 Validator Registration Attack

**Vector**: Attacker registers themselves as a validator to gain signing power.

**Mitigation**: `POST /bridge/validators/register` requires a signature proving ownership of the address being registered. In production, validator registration should be restricted to authorized operators (governance-controlled in v0.7.3).

**Residual risk**: No governance gate on validator registration in the current code. Any address with a valid signature can register. Mitigation: validator registration is an operational action performed by chain operators, not exposed to end users. The RPC endpoint should be firewalled to internal networks in production.

**Status**: ⚠️ Partially mitigated. Governance gate (v0.7.3) is implemented but validator registration RPC is not governance-gated at the code level.

### 3.9 HTLC Secret Reveal Front-Running

**Vector**: Attacker observes the secret being revealed on the destination chain and front-runs the source chain claim.

**Mitigation (v0.9.0 B4)**: The HTLC timelock ordering ensures `dest_timelock < source_timelock`, giving the buyer time to claim on the source chain after the seller reveals on the destination chain. The secret is revealed in the `complete_swap()` call which atomically releases funds.

**Residual risk**: If the gap between dest and source timelocks is too small and network latency is high, the buyer might not have enough time to claim on the source chain before the source timelock expires. Mitigation: `dest_timelock_margin_blocks` (default 20) provides adequate gap.

**Status**: ✅ Mitigated by timelock ordering.

### 3.10 HTLC Timelock Expiry Race

**Vector**: Attacker waits until just before the timelock expires, then tries to simultaneously claim and refund.

**Mitigation (v0.9.0 B4)**: The `HTLCContract.complete_swap()` and `refund_swap()` methods are called within a single DB session with atomic balance transfers. Only one can succeed — the first to commit wins. The status check (`SwapStatus.OPEN`) prevents double-spend.

**Residual risk**: In a distributed system with multiple nodes, concurrent calls to different nodes could race. Mitigation: DB-level transaction isolation prevents concurrent commits. For multi-node deployment, a distributed lock or consensus-level serialization may be needed.

**Status**: ✅ Mitigated for single-node. ⚠️ Multi-node race requires further testing (v0.9.0 chaos testing).

### 3.11 HTLC Contract Account Drain

**Vector**: Attacker attempts to withdraw funds from the HTLC contract escrow account (`HTLC_CONTRACT_ADDRESS`) without a valid swap.

**Mitigation (v0.9.0 B4)**: The `HTLC_CONTRACT_ADDRESS` is a reserved address. Funds can only leave it via `complete_swap()` (requires valid secret + open swap) or `refund_swap()` (requires expired timelock + open swap). Both methods verify swap state and transfer within a DB session.

**Residual risk**: If the contract address is used in other code paths (e.g., direct balance manipulation), funds could be drained. Mitigation: the address is a well-known constant, not user-configurable. No other code path transfers from this address.

**Status**: ✅ Mitigated.

### 3.12 Settlement Proof Chain Tampering

**Vector**: Attacker modifies or reorders proof records to make a fraudulent settlement appear legitimate.

**Mitigation (v0.9.0 B3)**: Each `EscrowProofRecord` includes a `previous_proof_hash` field creating a tamper-evident chain. Modifying any proof invalidates all subsequent proofs. The chain is: lock → verification → execution → release → settlement.

**Status**: ✅ Mitigated by hash chaining.

### 3.13 Payout Envelope Nonce Collision

**Attack/failure**: two payout envelopes signed against the same committed
nonce (nonce is read from chain state, not the ledger) collide — one seals,
the other burns its rebroadcast budget forever awaiting a manual re-sign,
and a manual send occupying that nonce can strand the deposit.

**Mitigation**: payouts are serialized — at most one `SUBMITTED` envelope in
flight; rebroadcasts reuse the exact stored envelope (never re-signed); the
sweep auto-abandons only when the account nonce has passed the envelope
nonce AND it is unsealed. Manual sends from the payout account are
forbidden — all movement goes through `bridge_monitor.admin` ledger rows.

### 3.14 Head-of-Line Blocking

**Failure mode**: serialization trades nonce collisions for queue blocking —
one `SUBMITTED` row that can neither seal nor abandon gates every deposit
behind it forever.

**Mitigation**: `_check_queue_health` alerts when the oldest `SUBMITTED`
outlives `BRIDGE_STUCK_PAYOUT_BLOCKS` and when `PENDING_RETRY` depth reaches
`BRIDGE_QUEUE_ALERT_DEPTH`; the alert names the row and the release path
(`abandon-and-resign` / `write-off` + `manual-payout`).

### 3.15 Dust and Funding-Source Confusion

**Attack**: dust inflows or operator float top-ups taking the deposit path —
each unexplained inflow either fails on a missing recipient (alert noise) or,
worse, is paid out as a deposit that never was one.

**Mitigation**: sub-minimum deposits land as `FAILED` rows (recorded, not
invisible); `BRIDGE_FUNDING_SOURCES` sender addresses are recorded `FUNDING`
and never paid out — the match is on the Ethereum-side `from_address`,
case-insensitive, so a case-variant sender still matches.

### 3.16 Payout Wallet and Hot-Key Exposure

**Attack**: the payout signing key is loaded in an internet-facing hub
process — key theft drains the float and can sign arbitrary payouts.

**Mitigation**: dedicated `BRIDGE_PAYOUT_*` wallet with bounded float;
per-deposit caps (`BRIDGE_MAX_PAYOUT_FRACTION` + absolute
`BRIDGE_MAX_PAYOUT_AIT`, stricter wins, absolute applies even when the
balance RPC is down); float alert counts *available* balance after committed
payouts. Residual: a stolen key can spend the float — keep it minimal and
never reuse it for treasury (pre-mainnet item: funding moves to a separate
wallet).

### 3.17 Lost-Owner Bridge Contract

**Failure mode**: the deployed Sepolia `CrossChainBridge`
(`0x24403CCff489D9355A534D34d4F88bC5b3EcF6FA`) has a permanently unreachable
`owner()` — the deployer key was lost. Unpaused and able to receive funds
forever: deposits sent there are irrecoverable and owner functions can never
execute.

**Mitigation**: deprecated in `contracts/deployments-bridge-sepolia.json`;
`fleet-config-check.sh` FAILs on the address appearing in live config;
replacement deploy with a 2-of-3 Safe owner is part of the key-split work.

### 3.18 Price Movement Between Pricing and Payout

**Attack/failure**: a retry repricing after oracle movement could pay a
different amount than the deposit was first quoted — and an oracle outage
left rows that could have submitted a 0-AIT payout.

**Mitigation**: price lock — the first computed `ait_amount` is stored and
authoritative; retries pay exactly it; rows with `amount_ait='0'` are treated
as unpriced and recompute once. Oracle inputs (ETH/USD, AIT/USD) are stored
on the row for auditability.

## 4. Configuration Summary

> **Defaults (post-#3078):** Fresh deployments keep `bridge_release_enabled=false`.
> Sepolia ETH↔AIT uses the **trusted custodian** model documented in
> [bridge-custodian.md](../security/bridge-custodian.md). Cryptographic release
> (`bridge_multisig_enabled`, `bridge_require_merkle_proof`, validator set) is
> implemented and regression-tested but off until an operator enables it
> explicitly — see [2-bridge-cross-chain.md](../features/2-bridge-cross-chain.md).

| Flag | Default | Production | Risk if misconfigured |
|------|---------|------------|----------------------|
| `bridge_release_enabled` | `False` | `False` on new fleets; enable only after validator set + Merkle path are ready | `True` without layers weakens the RPC release fence |
| `bridge_multisig_enabled` | `False` | `True` only when running trust-minimized cross-island release | Off = single-signer verification when release is enabled |
| `bridge_multisig_threshold` | `3` | `3` (minimum) | Lower = easier to forge proofs |
| `bridge_multisig_validators` | `5` | `5` (minimum) | Lower = easier to collude |
| `bridge_block_signature_required` | `True` | `True` when block-header checks are in use | Disabling allows unsigned block headers |
| `bridge_require_merkle_proof` | `False` | `True` when Merkle enforcement is enabled | Off = proofs without inclusion evidence may be accepted |
| `bridge_verification_mode` | `in_process` | `in_process` | `oracle` mode is stub (NotImplementedError) |
| `bridge_min_confirmations` | `3` | `3` | Lower = less finality before release |
| `bridge_finality_blocks` | `6` | `6` | Lower = less finality for large transfers |
| `bridge_large_transfer_threshold` | `10000` | `10000` | Higher = more transfers bypass full finality |
| `bridge_validator_set_grace_period` | `7200` | `7200` | Higher = longer window for stale-set attacks |
| `multi_validator_consensus_enabled` | `False` | **`True`** (after soak) | Off = single-validator PoA, centralized block production |

### Settlement / HTLC env keys (historical — not live bridge release defaults)

Inter-chain HTLC **writes** are retired (#2385): mutating `/bridge/settlement/*` and
trading lock-escrow paths return HTTP 410. Read endpoints for existing escrows remain.
`escrow_enabled` / `escrow_htlc_*` still exist on `ChainSettings` for legacy reads and
tests; they **do not** open the bridge confirm/release path — only `bridge_release_enabled`
(with multisig/Merkle when enabled) does. Do not treat these rows as production knobs for
new cross-chain traffic; live Sepolia ETH↔AIT uses the [custodian model](../security/bridge-custodian.md).

| Flag | Code default | Notes |
|------|--------------|-------|
| `escrow_enabled` | `True` | Bookkeeping gate for legacy settlement reads; alone does **not** enable bridge confirm (#4769) |
| `escrow_htlc_enabled` | `True` | Historical HTLC settlement config; mutating RPC retired |
| `escrow_htlc_contract_address` | `""` | Optional deployed contract address when settlement was active |
| `escrow_timeout_default` / `escrow_timeout_large` | `3600` / `86400` | Timelock defaults for retired settlement path |

## 5. Residual Risk Summary (After v0.9.0 B4)

| Risk | Severity | Mitigation | Timeline |
|------|----------|------------|----------|
| Colluding validator majority can forge proofs | High | Multi-validator consensus (v0.7.5) | Soak test pending |
| Multi-node HTLC timelock race | Medium | Chaos testing (v0.9.0) | Testnet + chaos tests |
| Bridge transfer replay protection is in-memory | Medium | Migrate to DB-persisted proof tracking | Future hardening |
| No governance gate on validator registration RPC | Medium | Governance-controlled registration (v0.7.3) | Implemented but not enforced at RPC level |
| External oracle is a stub | Low | In-process verification is active | v0.7.4 oracle deferred |
| Single-validator PoA centralized block production | Medium | v0.7.5 consensus activation | Soak test pending |
| No external security audit for HTLC settlement | High | External audit firm | v0.9.0 audit pending |
| Payout hot key theft drains the float | Medium | Dedicated wallet + per-deposit caps + committed-float alerts | Funded; bounded |
| Frozen bridge contract can still receive funds | Medium | Deprecated record + fleet-check FAIL on config use | Safe-owned redeploy pending (key split) |
| Oracle mispricing at first pricing locks a wrong amount | Low | Prices stored on row; manual-payout is the correction path | Accepted |

## 6. Audit History

| Audit | Date | Findings | Status |
|-------|------|----------|--------|
| Bridge security audit | 2026-06-18 | Bug #3 (Critical): Proposer sig not checked vs validator set. Bug #4 (High): Merkle proof silently skipped. | ✅ Fixed, regression tests passing |
| HTLC contract review | 2026-06-30 | B4 integration: Python-native HTLCContract mirrors CrossChainAtomicSwap.sol. Fund movement via Account balance transfers. | ✅ Implemented, 12 tests passing |
| Consensus security review | 2026-06-29 | 6 Critical + 6 High findings in MultiValidatorPoA + PBFT | ⚠️ Code complete, NOT activated (soak test pending) |
| Payout lifecycle hardening | 2026-09-30 | Nonce collision fixed by serialization + envelope reuse; head-of-line + committed-float alerts; price lock; per-deposit caps; lost-owner contract deprecated | ✅ Shipped (BR-7, `974858a`/`5e6f7a8`/`551f068`) |

## 7. Testing Coverage

### Bridge Verification (v0.7.0–v0.7.2)

- `tests/test_bridge_security_audit_fixes.py` — 6 tests (Bug #3 + Bug #4 regression)
- `tests/test_v072_bridge_verification.py` — 32 tests (Merkle proofs, block headers, finality, validator sets)
- `tests/test_v071_bridge_security.py` — 18 tests (multi-sig, validator registration, threshold)

### HTLC Settlement (v0.9.0)

- `tests/test_settlement.py` — retirement refusals, legacy reads, proof chain, and timeout handling.

### Pending Test Coverage

- **Chaos testing**: Network partitions, timeout races, Byzantine validators on both chains
- **Multi-node integration**: 3+ node testnet with HTLC settlement across nodes
- **External audit**: Bridge security firm review of HTLC + proof verification

## 8. Critical Path to Production

```
Current state (2026-12):
  ✅ Bridge proof verification (Merkle + signatures + finality) — off by default (`bridge_release_enabled=false`)
  ✅ Sepolia custodian payouts documented ([bridge-custodian.md](../security/bridge-custodian.md))
  ⚠️ Inter-chain HTLC settlement writes retired (#2385); legacy reads + regression tests remain
  ✅ Bridge + settlement regression tests in `apps/blockchain-node/tests/`

Remaining:
  1. v0.7.5 consensus activation — 3+ node testnet, 48h soak, 1 Byzantine
  2. v0.9.0 chaos testing — partition/timeout/Byzantine scenarios
  3. External security audit — bridge + HTLC settlement review
  4. Production config hardening — set all "Production" column values
  5. v1.0.0 production readiness — monitoring, alerting, incident response
```

## 9. References

- [Release Status](../releases/STATUS.md) (Security Audit Summary) — Bug #3/#4 fixes.
  > **Historical:** June 2026 `releases/AUDIT.md` write-up was archived.
- [Release Status](../releases/STATUS.md) — All releases, config defaults, audit summary
- [v0.9.0 Change Log](../releases/2026/README.md#v090) — Atomic settlement release
- [v0.7.2 Change Log](../releases/2026/README.md#v072) — Bridge verification (Merkle proofs)
- [v0.7.1 Change Log](../releases/2026/README.md#v071) — Bridge security (multi-sig)
- [General Threat Model](../security/threat-model.md) — Platform-wide threats
- `apps/blockchain-node/src/aitbc_chain/cross_chain/bridge.py` — Bridge implementation
- `apps/blockchain-node/src/aitbc_chain/cross_chain/settlement.py` — legacy escrow reads and retired settlement behavior
