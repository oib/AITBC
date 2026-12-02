# EVM Rental Lane — Activation Status (#3070)

**Status: DORMANT — do not enable `COORDINATOR_EVM_RENTAL_ENABLED` on a live
coordinator until every item under "Remaining activation requirements" is
closed.**

The EVM rental lane lets a buyer fund an `AIPowerRental` agreement directly
on-chain (`createProtectedRental` → provider `acceptAgreement` →
`startRental`) while the coordinator verifies the receipt and binds it to a
signed energy quote. The lane is gated off by default: the coordinator
refuses new EVM-route funding with HTTP 422 unless
`COORDINATOR_EVM_RENTAL_ENABLED` is set (`payments_funding._EVM_RENTAL_ENABLED`).

## What #3070 hardened (code-complete, awaiting deployment)

Contract (`contracts/contracts/AIPowerRental.sol`):

- `createProtectedRental` takes a `_quoteDigest` (non-zero, stored in
  `RentalEnergyTerms.quoteDigest`, readable via `agreementQuoteDigest`) —
  the chain-side half of quote binding.
- `settlementUnitScale` is bounded to `[1e18, 1e36]` — a scale of 1 can no
  longer collapse the energy floor.
- `submitPerformance` requires `msg.sender == agreement.provider`; verifier
  revert / malformed returndata / explicit `false` all land in the same
  unverified path (`withinSLA=false`), and only `true` reaches the SLA branch.
- `acceptAgreement` + `providerAccepted` — the named provider must consent
  before `startRental` pulls funds; `startRental` also re-validates that
  provider and consumer are still authorized.
- `startRental` enforces `fundingDeadline = createdAt + MAX_FUNDING_DELAY`
  (1 day) for protected agreements — the pinned floor cannot be funded
  arbitrarily late.
- `slaPenaltyBps` / `performanceSubmissionWindow` are snapshotted per
  agreement at creation; owner changes no longer re-price live agreements.
- `feeRecipient` is separate from `owner()`; `renounceOwnership` reverts;
  `expireDispute` settles a dispute stuck past `DISPUTE_TIMEOUT` (30 days)
  through the normal SLA path.

Coordinator (`payments_funding._confirm_evm_agreement_terms`): after the
receipt binds tx → chain → contract → agreement id, the agreement is read
back on-chain and must match the signed quote — provider, consumer, duration,
principal, total charge, model, live status, and `quoteDigest ==
sha256(quote.canonical_json())`. Mismatch → payment `failed`; unreadable →
stays `pending` (fail closed).

Settlement path (CRIT-2, code-complete, awaiting deployment):

- The dispatch gate accepts `confirmed` EVM payments
  (`jobs._PAYMENT_DISPATCHABLE_STATES`), so a funded rental unblocks the
  job immediately.
- `completeRental`/`disputeRental`/`cancelRental` are `onlyParticipant` —
  the coordinator deliberately has **no** write path. The participant
  wallets settle on-chain via the CLI runbook
  `aitbc market gpu agreement-settle | agreement-dispute | agreement-cancel`
  (builders in `cli/aitbc_cli/utils/evm_contract.py`).
- `EvmSettlementSweeper` (`COORDINATOR_EVM_SETTLEMENT_SWEEP_*`, default
  on) mirrors the agreement's on-chain `RentalStatus` onto the
  `JobPayment`: `Completed` becomes `released`; `Cancelled` becomes
  `refunded` (post-funding this is only reachable via a consumer-win
  `resolveDispute` — #3515 flips dispute resolution to a terminal status,
  provider win → `Completed`, consumer win → `Cancelled`); an unresolved
  `Disputed` becomes `disputed`; `Active` stays `confirmed`; anything
  unreadable fails closed.
- The coordinator release/refund routes refuse `payment_method=="evm"`
  with HTTP 409 — there is no coordinator escrow leg to settle.

## Remaining activation requirements (NOT done — protocol work)

1. **Contract deployment.** None of the hardened functions exist on any
   deployed `AIPowerRental`; the readback *requires* `agreementQuoteDigest`,
   so an old contract leaves every payment `pending` forever (safe but
   dead). Deploy the new contract, then set
   `ENERGY_RENTAL_CONTRACT_ADDRESS` (quote `evm_contract`) and
   `AIPOWER_RENTAL_CONTRACT_ADDRESS` consistently.
2. **Quote digest convention.** The buyer must pass
   `bytes32 = sha256hex(EnergyQuote.canonical_json())` — i.e.
   `EnergyQuote.digest_sha256()` — as `_quoteDigest` when calling
   `createProtectedRental`. The CLI has no protected-create builder yet;
   `aitbc market gpu agreement-create` still uses legacy `createRental`,
   which carries no digest (acceptable only while
   `requireProtectedRentals` is off — protected-only mode makes it
   unusable).
3. **Provider accept flow.** Providers need a way to call
   `acceptAgreement(agreementId)` (cast/wallet or a future CLI command)
   between agreement creation and `startRental`; `_buy_evm` fails early
   with guidance when `providerAccepted` is false.
4. **DisputeResolution wrapper.** Still operationally incoherent under the
   normal topology (it must own the rental for `resolveDispute`, which also
   makes it `feeRecipient`-adjacent and `onlyOwner` for arbitration). With
   `feeRecipient` split out, fees no longer trap in the wrapper, but the
   ownership hand-off remains a deployment decision, not a code fix.
5. **Performance verifier.** `ZKReceiptVerifier.verifyPerformanceProof`
   still reverts unconditionally (#1100) — every submission settles at the
   SLA penalty branch until a real circuit lands. The contract now handles
   all failure shapes uniformly, but `withinSLA` can never be true.
