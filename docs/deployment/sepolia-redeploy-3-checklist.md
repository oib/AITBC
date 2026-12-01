# SEPOLIA-REDEPLOY-3 — CrossChainBridge #795/#1463 cutover checklist

`#3787`. Everything below is **the operator's own action**: this document
names commands, calldata shapes and verification reads; it never holds a
key, and every send is the operator's line. Shape follows
`bc2-sepolia-redeploy-checklist.md` (SEPOLIA-REDEPLOY-1/2).

## 0. Givens and boundaries

- Live contract today: `0x29D59bb1Ceb83A894Cc5a41dd99eb80f28A38ed9`
  (SEPOLIA-REDEPLOY-2, 2026-11-08, bytecode = `503e08e53`+`d215d1a8c`).
- New contract source: current `main` — carries `4786440228` (#795 quorum
  redesign) and `f5b39bab21`/`d338967f3` (#1460/#1461/#1463 EIP-712 sigs).
  Both verified ancestors of `a7e758c9b9`.
- Deploy path unchanged: `contracts/scripts/deploy-bridge.js` — fails
  closed (deployer-owned or unpaused end-state throws). Dry-run on
  hardhat at `a7e758c9b9` verified green (deploy → pause →
  transferOwnership(Safe) → all post-deploy asserts).
- Rehearsal tooling already speaks the new formats:
  `contracts/scripts/rehearsal/roundtrip.js` produces EIP-712
  `BridgeConfirmation` signatures and calls `addValidator(addr, weight)`;
  `safe-exec.js` does Safe-signed owner calls with negative checks.

## 1. Live state snapshot (read 2026-12-01 ~17:45 UTC, public RPC)

| read | value |
|---|---|
| `paused()` | **false** — live and unpaused |
| `requestCounter()` | **1** |
| `owner()` | `0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7` (2-of-3 Safe) |
| `feeRecipient()` | `0x5f659B20a89279c815B5b8b98b423E26E2737032` |
| `activeValidators[0..2]` | `0x5f659B…7032`, `0xD7011e…3D3C`, `0x7bD563…91D2` |
| request 1 | Sepolia→chain 1, AIT `1e18`, recipient = Safe, status **CONFIRMED**, createdAt 2026-11-08 17:15 UTC |
| `supportedTokens(AIT 0x87fCf1bB…)` | active, bridgeLimit 1M e18, fee 100 bps, no whitelist |
| `supportedChains` | constructor-seeded chain 1 "Ethereum" (new contract seeds the same — no Safe exec needed) |

Request 1 is 23-day-old rehearsal residue: past `BRIDGE_TIMEOUT` and
`COMPLETION_TIMEOUT`, so `confirmBridge`/`finalizeConfirmed` revert on it
and `cancelBridge` (sender-or-owner, principal-only refund) is permitted.
It lives in the old contract's storage only — it cannot affect the new
deployment.

## 2. What changes for the operator (vs REDEPLOY-2)

- **No `setRequiredConfirmations` exists anymore.** Quorum is derived:
  `quorumFor(n) = max(2, ⌊2n/3⌋+1)` over the live validator set,
  snapshotted per request as `requiredAtCreation`. Truth table:
  n=2→2, 3→3, 4→3, 5→4, 6→5.
- **Validator-count decision is now a liveness decision.** With the
  current 3 EOAs, q=3 — *every* validator must confirm every request; one
  validator down stalls all bridging. A 4th validator gives q=3 with
  one-drop tolerance. Decide deliberately (Open questions §8).
- `addValidator(address, uint256 weight)` — weight is stored/emitted but
  unused in counting (reserved); `weight=1` is correct.
- `MIN_QUORUM=2` floor: `removeValidator` cannot shrink below 2 active;
  `addValidator` caps at 16.
- `finalizeConfirmed(requestId)` is **permissionless** — anyone can push
  a fully-confirmed request to COMPLETED.
- **Signature format flips to EIP-712**: `confirmBridge` now wants a
  `signTypedData` over `BridgeConfirmation{requestId, lockTxHash}` in
  domain `{name:"CrossChainBridge", version:"1", chainId,
  verifyingContract}`. `roundtrip.js` already produces exactly this. If
  any *automated* service (not the rehearsal scripts) produces live
  confirm signatures, it must be switched **before** cutover or
  confirmations stall — verify who signs today (§8.4).

## 3. Pre-sign checks (before the deploy tx)

1. Suites green on the deploy commit — verified at `a7e758c9b9`:
   forge CrossChainBridge suites 126/126, hardhat `CrossChainBridgeSig1463`
   3/3. Re-run if main moves before deploy day.
2. Disposable deployer key generated + funded (~0.05 Sepolia ETH); never
   a Safe signer. `DEPLOYER_KEY_FILE` keeps it out of env/argv/history.
3. `BRIDGE_OWNER_SAFE=0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7`,
   `BRIDGE_FEE_RECIPIENT=0x5f659B20a89279c815B5b8b98b423E26E2737032`
   (unchanged from live), `BRIDGE_REQUIRE_CHAIN_ID=11155111`.
4. Pre-flight reads on the OLD contract: `requestCounter` still 1 and no
   PENDING/CONFIRMED-in-window requests — if organic traffic appeared,
   let it drain or handle explicitly before cutover.

## 4. Deploy

```bash
cd contracts
BRIDGE_OWNER_SAFE=0xdd32…aC7 BRIDGE_FEE_RECIPIENT=0x5f65…7032 \
DEPLOYER_KEY_FILE=<path> BRIDGE_REQUIRE_CHAIN_ID=11155111 \
BRIDGE_DEPLOY_RECORD=deployments-bridge-sepolia.json \
npx hardhat run scripts/deploy-bridge.js --network sepolia
```

Script asserts end-state: `owner()==Safe`, `paused()==true`,
`chainValidators(1,0)` reverts (nothing seeded), `requestCounter==0`,
record written `status:"verified"`. Any failure leaves a
`post-deploy-failed` record entry — the address is never lost (#3662).

## 5. Safe configuration execs (fresh nonce map — do NOT reuse old plans)

Order matters: **all validators before unpause** — `requiredAtCreation`
snapshots the set size at request creation, so the first request must not
land under a partial set.

1. `addValidator(validator, 1)` ×N — validator EOAs per §8.1 decision
   (default: reuse the three live EOAs, or three + one new).
2. `addSupportedToken(0x87fCf1bB267bd4d56539b22f4e44137dcf71423a,
   1000000e18, 100, false)` — mirror live: AIT, 1M bridgeLimit, 100 bps,
   no whitelist.
3. `unpause()`.

`safe-exec.js` runs one owner call per invocation with in-process
signatures and built-in negative checks; `REHEARSAL_OWNER_CALL` names the
function (read-back map covers the standard calls — extend it if a call
lacks a read-back).

## 6. Rehearsal roundtrip (before cutover)

```bash
REHEARSAL_KEYS_DIR=<rehearsal-sepolia keys> \
SEPOLIA_RPC_URL=<rpc> SAFE_ADDRESS=0xdd32…aC7 \
BRIDGE_ADDRESS=<new> REHEARSAL_BRIDGE_ALLOWLIST=<new> \
node scripts/rehearsal/roundtrip.js
```

`REHEARSAL_BRIDGE_ALLOWLIST` is **required**: the deploy record makes the
new address "live" in `deployments-bridge-sepolia.json`, and the guard
refuses Safe-signed calls at ledger-live bridges without it (#3650). The
roundtrip exercises deploy-shaped token → approve → initiateBridge →
3× EIP-712 confirmBridge → finalize → sweep, with read-backs at every
step.

## 7. Cutover

1. Pre-cutover check: old contract `requestCounter` unchanged, no new
   PENDING requests.
2. `/etc/aitbc/aitbc-bridge-monitor.env` on hub:
   `BRIDGE_CONTRACT_ADDRESS=<new>` → `systemctl restart
   aitbc-bridge-monitor` → verify config-status + ledger head.
3. Check every other consumer of the env var: `apps/exchange/
   simple_exchange/config.py` reads `BRIDGE_CONTRACT_ADDRESS` — confirm
   which unit/env file carries it on hub (and any other node) and update
   + restart accordingly.
4. Between env update and restart the monitor reads the old contract —
   harmless (it just sees zero new activity).

## 8. Retire old + open questions

- `deployments-bridge-sepolia.json`: set `deprecated: true` on
  `0x29D59…` with reason "superseded by SEPOLIA-REDEPLOY-3".
- **Recommended:** Safe `pause()` on the old contract post-cutover — it is
  unpaused today and would keep serving legacy-format requests as a
  zombie bridge. `cancelBridge` carries no `whenNotPaused`, so exits
  still work while paused.
- Optional cleanup: Safe `cancelBridge(1, "superseded by REDEPLOY-3")` on
  the stale CONFIRMED request — cosmetic either way.

### Open questions for the operator

1. **Validator count**: 3 EOAs → q=3 zero-tolerance, or add a 4th → q=3
   with one-drop tolerance. Bridge liveness hinges on this.
2. **feeRecipient**: keep `0x5f659B…7032` (current) — confirm.
3. **Stale request 1**: cancel via Safe now, or leave as harmless residue.
4. **EIP-712 signer audit**: confirm no automated service produces live
   `confirmBridge` signatures outside the rehearsal scripts — if one
   exists it must flip format before cutover.
5. **Old-contract pause**: approve the post-cutover `pause()` exec.

## 9. Post-deploy verification

- Read-backs pinned to receipt blocks: `owner()`, `paused()`,
  `activeValidators(i)`, `validators(addr).isActive`, `quorumFor(n)`,
  `supportedTokens(AIT)`, `requestCounter==0` after smoke.
- Source verified on Sepolia explorer (hardhat-verify or equivalent).
- Roundtrip §6 green = live smoke proof.
- `check-rules-deployed.sh` / monitoring: no new series expected — the
  bridge alerts key off the monitor env, which now points at the new
  address.

## Rollback

- **Pre-cutover**: do nothing — old contract untouched, env unchanged.
- **Post-cutover**: repoint env back to `0x29D59…` only if the new
  contract is broken AND has `requestCounter==0`. The old bytecode still
  verifies legacy signatures — it remains usable but deprecated; prefer
  forward-fix.
