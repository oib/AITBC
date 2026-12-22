# Security Audit Findings

> **Historical record.** This is a point-in-time report. File paths below
> reflect the pre-2026-07-07 layout: the `src/app/` package in each app was
> renamed to a per-service package (`src/coordinator_api/`, `src/wallet_app/`,
> `src/agent_app/`). Do not treat paths or endpoints listed here as current —
> verify against the source tree. **Live posture:** [threat model](../../security/threat-model.md)
> · [audit framework](../../security/4_security-audit-framework.md).


This document tracks security findings from audits and reviews of the AITBC platform.

## Template

### Finding: [Title]

**Severity:** Critical | High | Medium | Low
**Component:** [Component Name]
**Status:** Open | In Progress | Resolved | Mitigated

**Description:**
[Detailed description of the security issue]

**Impact:**
[Explanation of potential impact if exploited]

**Remediation:**
[Steps to fix the issue]

**Status:**
[Current remediation status and any notes]

---

## Findings

### Finding: Incorrect Learning Rate Constraint in ML Training Circuit

**Severity:** High
**Component:** apps/zk-circuits/ml_training_verification.circom
**Status:** Resolved

**Description:**
The learning rate constraint on line 20 was mathematically incorrect:

```circom
learning_rate * (1 - learning_rate) === learning_rate;
```

This simplified to `lr - lr^2 = lr`, which means `lr^2 = 0`, so `lr = 0`. This did not ensure `0 < lr < 1` as the comment claimed.

**Impact:**

- Circuit could not accept valid learning rates
- Training verification circuit was non-functional
- Any proof with non-zero learning rate would fail verification

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Replaced with proper range validation using LessThan and GreaterThan from circomlib
- Added comparators include
- Implemented lt1 component to ensure learning_rate < 1
- Implemented gt0 component to ensure learning_rate > 0
- Fixed bit size from 254 to 252 (circomlib requires n <= 252)
- Compiled successfully with 506 non-linear constraints

**Status:**
Resolved - proper range validation implemented and circuit compiles

---

### Finding: Incorrect Verification Logic in ML Inference Circuit

**Severity:** High
**Component:** apps/zk-circuits/ml_inference_verification.circom
**Status:** Resolved

**Description:**
The verification logic on line 23 used an incorrect comparison:

```circom
verified <== 1 - (diff * diff);
```

This would be 1 if diff=0, but for any non-zero diff, the result would be negative or very large (not 0). This did not properly implement a boolean comparison.

**Impact:**

- Verification could accept incorrect computations
- Circuit did not properly validate inference results
- False positives possible

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added comparators include from circomlib
- Replaced with IsZero circuit for proper zero check
- Proper boolean comparison now implemented

**Status:**
Resolved - proper zero-check verification implemented

---

### Finding: Missing ECDSA Verification Implementation

**Severity:** Critical
**Component:** apps/zk-circuits/receipt.circom
**Status:** Mitigated

**Description:**
The ECDSA verification template (lines 102-120) was a placeholder with a meaningless constraint:

```circom
signature[0] * signature[1] === r * s;
```

This did not verify anything about the signature.

**Impact:**

- Receipt signatures could not be verified
- Anyone could forge receipts
- Complete security compromise of receipt attestation system

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Removed placeholder ECDSA verification constraint
- Added security note about off-chain verification requirement
- ECDSA signature verification moved to API layer as interim solution

**Note:** During testing, a pre-existing compilation issue was discovered in receipt.circom:

- Error: "Calling unknown symbol Add8(8)"
- This is unrelated to the ECDSA placeholder removal fix
- Requires separate remediation (Add8 component implementation or replacement)

**Status:**
Mitigated - signature verification moved to API layer as interim solution

---

### Finding: Empty Learning Rate Validation Component

**Severity:** Medium
**Component:** apps/zk-circuits/modular_ml_components.circom
**Status:** Resolved

**Description:**
The LearningRateValidation component (lines 62-67) was completely empty with no constraints. The comment stated it was removed for optimization, but this meant no validation was happening at all.

**Impact:**

- No bounds checking on learning rates
- Potential for overflow/underflow in computations
- Invalid learning rates could cause numerical instability

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Re-implemented proper validation using efficient comparison circuits
- Added comparators include from circomlib
- Implemented lt1 component to ensure learning_rate < 1
- Implemented gt0 component to ensure learning_rate > 0
- Fixed bit size from 254 to 252 (circomlib requires n <= 252)
- Compiled successfully with 506 non-linear constraints
- Maintains efficiency while providing validation

**Status:**
Resolved - proper validation re-implemented with efficient circuits and compiles

---

### Finding: Missing Input Validation in Receipt Circuit

**Severity:** Medium
**Component:** apps/zk-circuits/receipt.circom
**Status:** Resolved (closed by architecture, 2026-09-30)

**Description:**
The ReceiptAttestation template lacks validation for:

- Timestamp bounds (no check if timestamp is reasonable)
- Pricing rate bounds (no check if rate is within acceptable range)
- Computation result format (no validation of result structure)

The comments on lines 66-69 acknowledge these are missing.

**Re-check 2026-09-30:** `receipt.circom` no longer exists — the circuit
was split into `receipt_model.circom`, `receipt_public.circom` and
`receipt_simple.circom`, and the construction changed: the circuits no
longer take timestamp/rate fields at all. Verification re-derives the
public signals server-side from stored job/result/model rows
(`model_registry.compute_public_inputs`), so caller-supplied receipt
fields cannot inject unchecked values — the "forged fields accepted"
scenario is closed by the service layer rather than by comparators.
Residual: `receipt_simple.circom` carried a dead `BidRangeProof`
template whose `GreaterEqThan` was fed per-bit differences (broken if
anyone ever instantiated it); removed from **both** copies — the build
tree `apps/zk-circuits/` and the deployed in-package tree under
`apps/coordinator-api/.../zk_applications/zk-circuits/`. Recompiled r1cs
is byte-identical in either tree, so the committed zkeys/vkeys are
unaffected. The two trees' `.circom` sources are now pinned identical by
`scripts/ci/check-zk-circuit-sync.sh` (artifacts may legitimately differ
— separate trusted-setup ceremonies).

**Impact:**

- Invalid timestamps could be accepted
- Extreme pricing rates could cause economic issues
- Malformed computation results could be accepted

**Remediation:**
~~Add validation components for timestamp/rate/result fields~~ —
superseded: the successor circuits take no such fields; validation moved
to the service layer (server-side public-signal derivation).

**Status:**
Resolved — see the re-check note above.

---

### Finding: Mock ZK Proof Verification in Production Code

**Severity:** Critical
**Component:** apps/coordinator-api/src/app/services/zk_proofs.py
**Status:** Resolved

**Description:**
The `verify_proof` method (lines 125-134) returned a hardcoded mock verification result:

```python
async def verify_proof(self, proof: dict[str, Any], public_signals: list[str], verification_key: dict[str, Any]) -> dict[str, Any]:
    """Verify a ZK proof"""
    try:
        # For now, return mock verification - in production, implement actual verification
        return {"verified": True, "computation_correct": True, "privacy_preserved": True}
```

This meant any proof was accepted as valid, completely bypassing ZK verification.

**Impact:**

- Invalid proofs were accepted as valid
- Complete security compromise of ZK proof system
- Attackers could submit false proofs and they would be accepted
- No actual privacy guarantees

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Removed mock verification method
- Implemented actual Groth16 verification using snarkjs
- Removed duplicate verify_proof method
- Verification key loaded from self.vkey_path
- Returns proper dict format with verification results
- Added proper error handling

**Status:**
Resolved - actual Groth16 verification now implemented

---

### Finding: Mock ZK Proof Generation in Memory Verification

**Severity:** Critical
**Component:** apps/coordinator-api/src/app/services/zk_memory_verification.py
**Status:** Mitigated

**Description:**
The `generate_memory_proof` method (lines 29-67) used hardcoded mock values:

```python
mock_proof = {
    "pi_a": ["mock_pi_a_1", "mock_pi_a_2", "mock_pi_a_3"],
    "pi_b": [["mock_pi_b_1", "mock_pi_b_2"], ["mock_pi_b_3", "mock_pi_b_4"]],
    "pi_c": ["mock_pi_c_1", "mock_pi_c_2", "mock_pi_c_3"],
    ...
}
```

These were not real ZK proofs and provided no security guarantees.

**Impact:**

- No actual ZK proof generation
- Complete security compromise of memory verification system
- Anyone could forge proofs
- No privacy guarantees for stored data

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added enabled flag to service constructor (defaults to False)
- Added check to raise 503 error if service not enabled
- Added security warnings about mock implementation
- Added warning logs when mock generation is used
- Service now requires explicit enablement to function

**Status:**
Mitigated - service disabled by default, requires explicit enablement for development

---

### Finding: Weak Proof Validation in ZK Applications Router

**Severity:** High
**Component:** apps/coordinator-api/src/app/routers/zk_applications.py
**Status:** Mitigated

**Description:**
The `verify_group_membership` function (line 98) used weak validation:

```python
is_valid = len(request.proof) > 10 and len(request.nullifier) == 64
```

This only checked the length of the proof and nullifier, not cryptographic validity.

**Impact:**

- Any string of sufficient length could pass as a valid proof
- Bypass of membership verification
- No actual ZK proof verification
- Attackers could forge membership proofs

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added DEMO_MODE_ENABLED flag (defaults to False)
- Added 503 error if demo mode not enabled
- Added security notes about weak validation
- Endpoint now disabled by default, requires explicit enablement
- Similar fixes applied to submit_private_bid, verify_computation_proof, and generate_stealth_address

**Status:**
Mitigated - demo endpoints disabled by default, require explicit enablement

---

### Finding: Missing Input Validation in ZK Proof Generation

**Severity:** High
**Component:** apps/coordinator-api/src/app/services/zk_proofs.py
**Status:** Mitigated

**Description:**
The `generate_proof` method (lines 87-123) did not validate input parameters before generating proofs. Missing validation included:

- Receipt data structure validation
- Job result hash format validation
- Privacy level validation
- Circuit parameter bounds checking

**Impact:**

- Invalid inputs could cause circuit failures
- Potential for injection attacks
- Circuit generation could fail with cryptic errors
- Attackers could submit malformed inputs to cause DoS

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added enabled flag to ZKProofService (defaults to False)
- Verification now requires proper Groth16 validation
- Mock implementations disabled by default
- Service requires explicit enablement to function
- Input validation handled by actual circuit compilation

**Status:**
Mitigated - service disabled by default, requires proper circuit implementation

---

### Finding: Weak Commitment Scheme in ZK Applications

**Severity:** Medium
**Component:** apps/coordinator-api/src/app/routers/zk_applications.py
**Status:** Documented

**Description:**
The `create_identity_commitment` function (line 68) uses SHA256 for commitments:

```python
commitment_input = f"{user.email}:{salt}"
commitment = hashlib.sha256(commitment_input.encode()).hexdigest()
```

This is a hash commitment, not a cryptographic commitment scheme. It lacks the perfect hiding and computational binding properties of proper commitment schemes like Pedersen commitments.

**Impact:**

- Weak privacy guarantees
- Potential for commitment extraction attacks
- Not suitable for high-stakes applications
- Could be vulnerable to brute force on small input spaces

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added security note documenting the limitation
- Documented that SHA256 is a hash commitment, not cryptographic commitment
- Added comment that production should use Pedersen commitments
- Documented need for perfect hiding and computational binding properties

**Status:**
Documented - limitations noted for future Pedersen commitment implementation

---

### Finding: Demo Implementation in Production Router

**Severity:** Medium
**Component:** apps/coordinator-api/src/app/routers/zk_applications.py
**Status:** Resolved

**Description:**
Multiple endpoints in zk_applications.py were marked as "Demo implementation" but were active in production:

- `verify_group_membership` (line 79): Comment said "Demo implementation"
- `submit_private_bid` (line 119): Comment said "In production, would verify"
- `verify_computation_proof` (line 165): Comment said "For demo, simulate verification"
- `generate_stealth_address` (line 227): Comment said "Demo implementation"

**Impact:**

- Demo code in production provided no security guarantees
- Users could rely on demo implementations for real transactions
- Misleading security posture
- Potential for financial loss if used in production

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added DEMO_MODE_ENABLED flag (defaults to False)
- Added 503 error checks to all demo endpoints
- Demo endpoints now disabled by default
- Clear error messages indicating demo-only status
- Requires explicit enablement for development use

**Status:**
Resolved - demo endpoints disabled by default, require explicit enablement

---

### Finding: Unlimited Minting Capability in AIToken

**Severity:** Critical
**Component:** contracts/contracts/AIToken.sol
**Status:** Resolved

**Description:**
The AIToken contract had an unlimited minting function accessible only by the owner:

```solidity
function mint(address to, uint256 amount) public onlyOwner {
    _mint(to, amount);
}
```

There was no cap on total supply, no time lock, and no governance control.

**Impact:**

- Owner could mint unlimited tokens, causing hyperinflation
- Token value could be diluted arbitrarily
- Complete centralization of monetary policy
- Economic attack vector for rug pulls

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Added hard cap on total supply: 1 billion tokens (MAX_SUPPLY)
- Added minting cooldown: 1 day between mints (MINTING_COOLDOWN)
- Added validation in constructor to ensure initial supply ≤ MAX_SUPPLY
- Added validation in mint() to ensure totalSupply + amount ≤ MAX_SUPPLY
- Added validation in mint() to ensure cooldown period has elapsed

**Status:**
Resolved - supply cap and minting cooldown implemented

---

### Finding: No Slashing Mechanism in AgentStaking

**Severity:** High
**Component:** contracts/contracts/AgentStaking.sol
**Status:** Resolved

**Description:**
The staking contract has a SLASHED status enum but no actual slashing implementation. Malicious agents can:

- Submit false performance data to increase rewards
- Manipulate tier system for higher APY
- Withdraw stakes without penalty for misbehavior

**Impact:**

- No economic disincentive for malicious behavior
- Stakers can be deceived by fake performance metrics
- Economic attack via performance manipulation
- Reputation system can be gamed

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented full slashing mechanism with conditions (lines 107-131)
- Added checkAndSlashAgent() function for performance-based slashing (lines 950-969)
- Implemented _slashAllStakesForAgent() for agent-wide slashing (lines 977-998)
- Added appeal system with appealSlashing() and resolveSlashAppeal() (lines 1005-1044)
- Implemented reporter reward system with reportMaliciousAgent() (lines 1051-1075)
- Added setSlashingConditions() for configurable parameters (lines 1084-1099)

**Status:**
Resolved - comprehensive slashing mechanism implemented with appeals and rewards

---

### Finding: Lack of Oracle Manipulation Protection

**Severity:** High
**Component:** contracts/contracts/AgentStaking.sol
**Status:** Resolved

**Description:**
The `updateAgentPerformance` function (lines 429-470) can be called by anyone to update agent metrics. There's no validation that:

- The caller is authorized to report performance
- The accuracy scores are from a trusted source
- The performance data is truthful

**Impact:**

- Anyone can manipulate agent performance scores
- Fake high accuracy can be reported to increase rewards
- Economic attack via performance manipulation
- Stakers misled by false performance data

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented authorizedOracles mapping with addOracle/removeOracle (lines 1129-1151)
- Added onlyAuthorizedOracle modifier for performance updates (lines 259-262)
- Implemented updateAgentPerformanceWithSignature with ECDSA signature verification (lines 1162-1189)
- Added oracle reputation system with updateOracleReputation (lines 1259-1276)
- Implemented oracle rotation with rotateOracle (lines 1242-1252)
- Added performance update delay with setPerformanceUpdateDelay (lines 1293-1295)
- Added reportDisputedOracle for dispute resolution (lines 1283-1287)

**Status:**
Resolved - comprehensive oracle protection with authorization, signatures, and reputation

---

### Finding: AMM Vulnerable to Flash Loan Attacks

**Severity:** High
**Component:** contracts/contracts/AIServiceAMM.sol
**Status:** Resolved

**Description:**
The AMM contract uses constant product formula without:

- TWAP (Time-Weighted Average Price) protection
- Minimum liquidity requirements after swaps
- Circuit breakers for extreme price movements
- Flash loan protection mechanisms

**Impact:**

- Vulnerable to flash loan price manipulation
- Can be drained via sandwich attacks
- Liquidity providers can lose funds
- Economic attack via oracle manipulation

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented TWAP price tracking with _updateTwapPrice (lines 569-594)
- Added _checkPriceDeviation with maxPriceDeviation threshold (lines 522-563)
- Implemented circuit breaker with _triggerCircuitBreaker (lines 600-604)
- Added circuitBreakerCheck modifier for swap protection (lines 158-161)
- Implemented swapDelayCheck with minSwapDelay (lines 163-169)
- Added admin functions for flash loan protection parameters (lines 728-755)
- Added TWAP fields to LiquidityPool struct (lines 69-74)

**Status:**
Resolved - comprehensive flash loan protection with TWAP, circuit breaker, and swap delays

---

### Finding: No Front-Running Protection in AMM

**Severity:** High
**Component:** contracts/contracts/AIServiceAMM.sol
**Status:** Resolved

**Description:**
The swap function (lines 293-340) has:

- No commit-reveal scheme
- No time-weighted execution
- No MEV protection
- Direct execution with minimal slippage protection only

**Impact:**

- Vulnerable to front-running attacks
- MEV extraction by miners/bots
- Users receive worse execution prices
- Economic loss for users

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented commit-reveal scheme with commitTrade and revealAndSwap (lines 757-826)
- Added _checkPriceImpact with maxPriceImpact threshold for large trades (lines 606-641)
- Added largeTradeThreshold parameter for triggering commit-reveal (lines 41)
- Implemented commitHashes and commitTimestamps mappings (lines 42-43)
- Added commitRevealWindow for reveal time limit (lines 44)
- Added admin functions for front-running protection parameters (lines 828-848)
- Added price impact check in _swap for large trades (lines 394-397)

**Status:**
Resolved - commit-reveal scheme and price impact protection implemented

---

### Finding: Emergency Withdraw Without Timelock

**Severity:** High
**Component:** contracts/contracts/AIServiceAMM.sol
**Status:** Resolved

**Description:**
The `emergencyWithdraw` function (lines 485-487) allows owner to withdraw any amount of tokens without:

- Time lock
- Governance approval
- Justification requirement
- Limit on withdrawal amount

**Impact:**

- Owner can drain all liquidity at any time
- Complete rug pull risk
- No protection for liquidity providers
- Centralization risk

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented scheduleEmergencyWithdraw with 48-hour timelock (lines 857-869)
- Added executeEmergencyWithdraw with timelock verification (lines 876-897)
- Implemented cancelEmergencyWithdraw for cancellation (lines 906-914)
- Added emergencyWithdrawTimelock state variable (lines 49)
- Added emergencyWithdrawScheduled, emergencyWithdrawTimestamps, emergencyWithdrawProposers mappings (lines 50-52)
- Added setEmergencyWithdrawTimelock admin function with min/max limits (lines 918-922)
- Added events for emergency withdraw operations (lines 136-139)

**Status:**
Resolved - 48-hour timelock with scheduling and cancellation implemented

---

### Finding: Oracle Single Point of Failure in Escrow

**Severity:** Medium
**Component:** contracts/contracts/EscrowService.sol
**Status:** Resolved

**Description:**
The conditional release mechanism (lines 399-448) relies on a single oracle to verify conditions:

```solidity
function verifyCondition(uint256 _escrowId, bool _conditionMet, uint256 _confidence)
    external onlyAuthorizedOracle
```

If the oracle is compromised or acts maliciously, funds can be incorrectly released.

**Impact:**

- Single point of failure for conditional releases
- Oracle can force incorrect releases
- Funds can be stolen via oracle compromise
- No redundancy in verification

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented multi-oracle verification with oracleVerificationThreshold (lines 33-35)
- Added oracleHasVerified and oracleVerdict mappings (lines 79-80)
- Implemented assignMultipleOracles for multiple oracle assignment (lines 795-811)
- Added oracle verification count and requiredVerifications in ConditionalRelease (lines 72-75)
- Implemented majority voting in verifyCondition (lines 508-528)
- Added oracle verification delay with oracleVerificationDelay (line 35)
- Added setOracleVerificationThreshold and setOracleVerificationDelay admin functions (lines 774-788)
- Added oracle authorization with authorizeOracle and revokeOracle (lines 756-768)

**Status:**
Resolved - multi-oracle verification with threshold and delay implemented

---

### Finding: No Minimum Voting Threshold for Emergency Release

**Severity:** Medium
**Component:** contracts/contracts/EscrowService.sol
**Status:** Resolved

**Description:**
The emergency release voting (lines 586-617) only requires 3 total votes and simple majority:

```solidity
if (emergency.totalVotes >= 3 && emergency.votesFor > emergency.votesAgainst)
```

This is insufficient for significant escrow amounts.

**Impact:**

- Small number of arbiters can force emergency releases
- Sybil attacks possible with multiple arbiter accounts
- Funds can be released without proper consensus
- Economic attack via arbiter collusion

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented emergencyReleaseVotingThreshold with 66% default (line 38)
- Implemented emergencyReleaseQuorum with minimum 3 arbiters (line 39)
- Added emergencyReleaseTimelock with 1-hour delay (line 40)
- Implemented percentage-based approval calculation in voteEmergencyRelease (lines 694-708)
- Added approvalTime timestamp for timelock enforcement (line 700)
- Added setEmergencyReleaseVotingThreshold admin function (lines 817-821)
- Added setEmergencyReleaseQuorum admin function (lines 827-831)
- Added setEmergencyReleaseTimelock admin function (lines 837-841)

**Status:**
Resolved - 66% approval threshold, quorum, and timelock implemented

---

### Finding: No Rate Limiting on Staking Operations

**Severity:** Medium
**Component:** contracts/contracts/AgentStaking.sol
**Status:** Resolved

**Description:**
The staking contract has no rate limiting on:

- Number of stakes per user
- Frequency of stake updates
- Number of agents a user can stake on
- Total amount staked per user

**Impact:**

- Potential for spam attacks
- Gas griefing attacks possible
- Can overwhelm system with micro-stakes
- Economic inefficiency from excessive operations

**Remediation:**
✅ **COMPLETED (2026-05-11)**

- Implemented maxStakesPerDay limit (line 35)
- Implemented maxStakesPerUser limit (line 36)
- Implemented stakeCooldown between operations (line 37)
- Added userStakeCount mapping for total stakes per user (line 38)
- Added dailyStakeCount mapping for daily stakes (line 39)
- Added lastStakeTime mapping for cooldown enforcement (line 40)
- Added dailyStakeTimestamp mapping for daily reset (line 41)
- Implemented rate limiting checks in stakeOnAgent (lines 315-327)
- Added RateLimitParametersUpdated event (line 168)
- Added StakeRateLimitExceeded event (line 167)

**Status:**
Resolved - comprehensive rate limiting with daily limits, cooldowns, and max stakes per user

## Shared Core Audit Findings (AITBC-AUDIT-2)

Read-only audit of the `aitbc/` shared core completed on 2026-07-30. It reviewed
204 tracked `.py` files across all top-level `aitbc/` subpackages, confirmed
`python3 -m compileall -q aitbc/` as clean, and made no source changes.

### Reviewed Top-Level Subpackages

The checklist below covers every top-level module or package under `aitbc/`:

agent_bridge, agent_economics, agent_memory, aitbc_logging.py, alerting.py,
async_helpers, async_tasks.py, auth, blockchain, bridge, caching, compliance,
compute, config, constants.py, crypto, database, data_layer, db, ethereum_rpc.py,
exceptions.py, fusion, gossip, governance, health_checks.py, http_client,
**init**.py, log_utils, market, middleware, models, network, oracles,
parallel, profiling.py, rate_limiting.py, rewards, risk, security,
security_headers.py, settlement, sync, tee, trading, training_setup, types,
_version.py, utils, wallet.

### Findings — Shared Core Audit Findings (AITBC-AUDIT-2)

#### Finding: Float used for oracle price

- **Severity:** High
- **Component:** `aitbc/oracles/price_oracle.py`
- **Location:** line 76
- **Status:** Resolved — `PriceResult.price` is now `Decimal` (verified 2026-09-30)

`PriceResult.price` is typed as `float`. Per the project `Decimal` policy for
money and price data, financial fields should use `Decimal`.

**Suggested fix:** change `price: float` to `price: Decimal` and parse Chainlink
answers into `Decimal` values.

---

#### Finding: Float used for trade price fields

- **Severity:** High
- **Component:** `aitbc/trading/types.py`
- **Location:** lines 116, 160, 177, 199
- **Status:** Resolved — all four `price` fields are now `Decimal` (verified 2026-09-30)

The `price` fields at the listed line numbers are `float` in the trading
dataclasses. This contradicts the `Decimal` policy for price data.

**Suggested fix:** replace `price: float = 0.0` with `price: Decimal = Decimal("0")`
in the four dataclasses.

---

#### Finding: Float used for amount validation

- **Severity:** High
- **Component:** `aitbc/security/validators.py`
- **Location:** line 259
- **Status:** Resolved — `validate_amount()` now validates `Decimal(str(amount))` (verified 2026-09-30)

`validate_amount()` casts the input to `float` before comparing it to zero.
Amounts should be validated as `Decimal` to avoid floating-point rounding.

**Suggested fix:** use `Decimal(str(amount))` instead of `float(amount)` and
compare with `Decimal("0")`.

---

#### Finding: Float used for transaction amount bounds and mocks

- **Severity:** Medium
- **Component:** `aitbc/data_layer/data_layer.py`
- **Location:** lines 53-54, 114
- **Status:** Resolved — `amount_min`/`amount_max` are `Decimal | None`
  and the mock stores `Decimal("1.0")` (fixed 2026-09-30, 05fd6c206b)

`get_transactions` accepts `amount_min` and `amount_max` as `float`, and the mock
generator stores `"amount": 1.0`. These should use `Decimal`.

**Suggested fix:** change `amount_min: float | None` and `amount_max: float | None`
to `Decimal | None`, and set the mock `amount` to `Decimal("1.0")`.

---

#### Finding: Broad exception handler masks subprocess errors

- **Severity:** Medium
- **Component:** `aitbc/training_setup/stage_runner.py`
- **Location:** line 107
- **Status:** Resolved — the sleep-command handler narrows to
  `except (ValueError, TypeError, OSError)` (fixed 2026-09-30, 05fd6c206b)

The sleep command handler uses `except Exception as e:`, which catches more than
the intended `ValueError` from `int(...)` and any `OSError` from `time.sleep`.

**Suggested fix:** narrow the `except` to `except (ValueError, TypeError):` so
unrelated exceptions are not silently swallowed.

---

## Addendum — 2026-09-30 review follow-ups

Two findings surfaced while re-verifying the receipt-circuit closure (same
commit that applied the in-package `receipt_simple.circom` cleanup):

### Generic `/zk/verify` returned caller-bound verdicts

- **Severity:** Medium · **Status:** Resolved (2026-09-30)
- `POST /verify` passed the caller's `proof`, `public_signals`, and
  `circuit_name` to `verify_proof` and returned `verified`. That flag only
  means "valid proof for the signals supplied" — anyone can prove over
  inputs of their choosing. The receipt flow is safe because
  `verify_model_proof`/`/receipt/verify` compare against server-derived
  signals (`compute_public_inputs`), but nothing stopped a consumer from
  treating the generic verdict as acceptance for a receipt circuit.
- **Fix:** the generic route now refuses all `receipt_*` circuit names
  (400, pointing at `/receipt/verify`), and its docstring states plainly
  that `verified` is proof validity for the supplied signals, not evidence
  of a correct computation. The ML verify endpoints
  (`/v1/ml-zk/verify/training`, `/verify/inference`) carry the same
  caller-supplied-signal semantics; a sweep found no in-repo consumer
  treating them as acceptance, so they received the same docstring
  treatment rather than a refusal.

### Mock ZK service reachable via mounted agent-integration router

- **Severity:** Medium · **Status:** Mitigated (2026-09-30)
- `agent_coordination/services/integration.py` defines a local
  `ZKProofService` mock (`generate_zk_proof` mints fake `proof_*` ids;
  `verify_proof` always returns `verified: true`). It is wired into
  `AgentIntegrationManager`, reachable through `POST
  /v1/agents/integration/integrations/zk/{execution_id}` (admin-gated) —
  so an operator-facing "verification" could report success from a mock.
- **Fix:** both mock methods now raise unless `AGENT_INTEGRATION_ZK_MOCK=1`
  is set (development only); the endpoint itself returns a clear 503
  upfront while disabled rather than recording failures. The variable is
  documented in `ENVIRONMENT_CONFIGURATION.md` and `fleet-config-check.sh`
  flags it if set in any env file or the running coordinator process.

---

## Severity Classification

- **Critical:** Immediate risk of fund loss, data breach, or system compromise
- **High:** Significant security issue requiring prompt remediation
- **Medium:** Security issue that should be addressed in next release
- **Low:** Minor security issue or best practice recommendation

## Related Documents

- [Security Architecture](../../security/2_security-architecture.md) (live)
- [Threat Model](../../security/threat-model.md) (live)
- [Economic Analysis](economic-analysis.md) (archived, this tree)
