# Bridge Sepolia rehearsal runbook (BR-9)

Rehearse the `CrossChainBridge` deploy on **Sepolia (chainId 11155111)** with a
throwaway 2-of-3 Safe before the real deployment (BR-1) is attempted. An agent
runs this runbook; every step is a script, not a web-UI walkthrough.

## Safety rules (hard constraints)

- **Sepolia only.** Every script refuses any chainId other than `11155111`.
- **Throwaway keys only.** The only keys used are
  `keys/rehearsal-sepolia/signer{1,2,3}` (KC-5). They hold Sepolia test ETH and
  must never be funded on mainnet. Scripts read them from the path in
  `REHEARSAL_KEYS_DIR` — which must end in `rehearsal-sepolia` — into memory
  only. Keys are never printed, logged, exported, passed as arguments, or
  written anywhere else.
- **The old deployer key is off limits.** The key that owns the old Sepolia
  bridge (`0x8180…3748`) is not used, derived from, funded from, or referenced
  by any step. Its 0.131 Sepolia ETH stays untouched. The rehearsal deployer
  is **signer1** (`0x5f659B20a89279c815B5b8b98b423E26E2737032`, operator
  decision).
- No Safe Transaction Service: signatures are collected and combined
  in-process by `safe-exec.js`.
- The rehearsal never appends to `contracts/deployments-bridge-sepolia.json` —
  `BRIDGE_DEPLOY_RECORD` redirects the deployment record to a scratch file.

## Prerequisites

1. `keys/rehearsal-sepolia/` populated (done — KC-5):

   | role | address |
   |---|---|
   | signer1 — deployer | `0x5f659B20a89279c815B5b8b98b423E26E2737032` |
   | signer2 | `0xD7011e3E289b2E0B6cAD0B9A29Ce18B0290e3D3C` |
   | signer3 | `0x7bD563129Fe0822BB413b8C20Cdda1187a7091D2` |

2. A repo checkout that contains the rehearsal commit, with `contracts/`
   installed: `cd contracts && npm ci` (node ≥ 24; on the IDE host install a
   runtime first, e.g. `~/.local/pipx/venvs/pre-commit/bin/nodeenv`).
   Run everything on the **IDE host** — the keys live here and must not be
   copied to any fleet node.

3. **Operator inputs (phase B only):**
   - **Sepolia ETH to signer1** `0x5f659B20a89279c815B5b8b98b423E26E2737032`.
     Local gas numbers (hardhat): Safe deploy ≈ 306,000, bridge deploy
     ≈ 2,588,000, one Safe exec ≈ 82,000 → ~3.0M gas total. At a conservative
     10 gwei that is ~0.03 ETH; send **0.05 ETH minimum, 0.1 ETH comfortable**
     (margin for price spikes and repeat runs).
   - **A public Sepolia RPC URL** — two endpoints that need no account
     (*verify at run time; public endpoints change*):
     `https://ethereum-sepolia-rpc.publicnode.com` or `https://sepolia.drpc.org`.

## Phase B — command list

```bash
# one-time per shell; no key material ever goes into the environment
export REHEARSAL_KEYS_DIR=/home/oib/windsurf/aitbc/keys/rehearsal-sepolia
export SEPOLIA_RPC_URL=<operator's Sepolia RPC URL>
cd <repo checkout>/contracts

# B1 — create the Safe (signer1 pays). stdout = Safe address only.
SAFE_ADDRESS=$(node scripts/rehearsal/safe-create.js)
echo "$SAFE_ADDRESS"

# B2 — deploy the bridge paused; ownership goes to the Safe in the same run.
#     The deployer key is read in-process from the key file; the record goes
#     to a scratch file, never deployments-bridge-sepolia.json. Fee recipient
#     is signer3: deploy-bridge.js refuses a fee recipient equal to the
#     deployer (signer1). BRIDGE_REQUIRE_CHAIN_ID and BRIDGE_DEPLOY_RECORD are
#     mandatory whenever DEPLOYER_KEY_FILE is set — the script refuses
#     without them before the key file is touched.
BRIDGE_REQUIRE_CHAIN_ID=11155111 \
DEPLOYER_KEY_FILE=$REHEARSAL_KEYS_DIR/signer1.key \
BRIDGE_OWNER_SAFE=$SAFE_ADDRESS \
BRIDGE_FEE_RECIPIENT=$(cat $REHEARSAL_KEYS_DIR/signer3.address) \
BRIDGE_DEPLOY_RECORD=/tmp/rehearsal-deployments-sepolia.json \
ETH_RPC_URL=$SEPOLIA_RPC_URL \
npx hardhat run scripts/deploy-bridge.js --network sepolia
#   note the "CrossChainBridge deployed: 0x..." line
BRIDGE_ADDRESS=0x<deployed bridge>

# B3 — read-only owner check.
BRIDGE_OWNER_SAFE=$SAFE_ADDRESS BRIDGE_ADDRESS=$BRIDGE_ADDRESS \
  node scripts/rehearsal/verify-bridge-owner.js

# B4 — one owner-only call through the 2-of-3 Safe: setFeeRecipient(signer1),
#      signed in-process by signer2 + signer3. Negative checks (single-sig
#      must fail, direct EOA call must revert) run automatically first.
SAFE_ADDRESS=$SAFE_ADDRESS BRIDGE_ADDRESS=$BRIDGE_ADDRESS \
  node scripts/rehearsal/safe-exec.js
```

Expected results:

- B1 prints the Safe address; stderr shows owners matching the three signer
  files and threshold 2.
- B2 prints `Post-deploy state:` with `owner` = Safe, `paused: true`, no
  validators/tokens/request seeded, and writes the record to
  `/tmp/rehearsal-deployments-sepolia.json`.
- B3 prints `"verdict": "OK"`.
- B4 prints both negative checks refused-as-expected — specifically: the
  single-signature attempt must fail with the kit's missing-signature error
  ("There is 1 signature missing" — the only accepted outcome, anything else
  rethrows), and the direct EOA call must revert with a `CALL_EXCEPTION`
  carrying OpenZeppelin's `Ownable: caller is not the owner` — then the
  execution tx hash with block number and gas used, and a read-back that
  asserts `feeRecipient` = signer1's address, `owner` = the Safe and
  `paused` unchanged; any mismatch exits non-zero.

## Reusing this flow for BR-1

Do not reuse the rehearsal keys or the rehearsal deployer for the real
deployment: BR-1 needs its own deployer key and a different Safe signer set.
The rehearsal signers are throwaway Sepolia-only keys — reusing them on
mainnet would carry a known-compromised-custody assumption into the real
bridge owner.

## Optional UI route (not used)

The Safe web UI (app.safe.global) can create the Safe and propose the same
transaction for the three browser wallets — kept only as a visual cross-check
of the script outputs. **Not used**: the rehearsal flow is fully scripted so
it can be replayed and audited.

## What phase A verified, what phase B must still show

Verified locally on hardhat (`test/RehearsalSafe.test.js`, 2/2): Safe v1.4.1
infra deploy, 2-of-3 Safe create via protocol-kit, bridge deployed paused and
owned by the Safe, `setFeeRecipient` executed with two locally collected
signatures, single-signature execution refused, direct EOA owner-call revert,
and the read-backs. `deploy-bridge.js` dry run green incl. the three new env
overrides; full hardhat suite 206/206 and forge 302/302.

Unverified until phase B (no chain RPC existed at phase A): the exact Sepolia
gas price, public-RPC reliability, and the deployed addresses of the real
Sepolia Safe infrastructure the protocol-kit resolves on chainId 11155111 —
the run asserts these itself via the chainId and owner guards.

## Rehearsal run 2026-10-13

Executed on node2 against the public Sepolia RPC
(`ethereum-sepolia-rpc.publicnode.com`) from a `git archive` export of
`56997c21b` plus the phase-B fixes (`44e3fa9e6`, `df8c6a70e`, `c0d1cf731`).
All public data; the throwaway key copies were shredded afterwards.

| step | tx hash | block | gas used |
|---|---|---|---|
| Safe 2-of-3 deploy (signer1 → SafeProxyFactory) | `0x10ad699649e733bdb1e65e660f57e5bab184006a4622e40e4fbe6c667fb2d0d1` | 11901331 | 1,483,741 |
| bridge deploy (`create`) | `0x0fd3744da9926ec494674d7b8015fdd3d2096df44d7bc0428213d76483f5cf0a` | 11901347 | 17,717,009 |
| `pause()` | `0x3ee57a286dae8f8db0988651ab82fdac8c8387014940e5c182ae728f8340daeb` | 11901348 | 129,177 |
| `transferOwnership(Safe)` | `0xc6e3325b1fd01d1327e0aff941a1e5d074a0df03fa7e2343c7fc35783d9436a9` | 11901349 | 30,424 |
| Safe `execTransaction` — `setFeeRecipient(signer1)`, signed by signer2+signer3, submitted by signer1 | `0xcfbf74c25a7f410638772a08ac8d14083b61a02c2a537ff714f6e1fd63cb907e` | 11901363 | 183,760 |

- Safe: `0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7` — read-back owners
  signer1/2/3, threshold 2.
- Bridge: `0xb78cE3e2Fd274ec19cb41AdBdF2bd1b5FBE81DA2` — read-back owner =
  Safe, `paused() = true`, fee recipient started as signer3 and read back
  as signer1 after the 2-of-3 execution.
- Negative checks: a single-signature Safe tx was refused by the kit before
  submission ("1 signature missing"); a direct EOA `setFeeRecipient` call
  reverted. Only the 2-of-3 execution changed state.
- signer1 (rehearsal deployer) spent ~0.0000195 ETH total — Sepolia gas
  price was ~0.001 gwei — leaving 49,980,455,576,294,224 wei of the
  original 0.05 ETH.

### Fixes this run exposed (all pushed)

- `44e3fa9e6` — `Array.map(getAddress)` passed the array index to viem as an
  EIP-1191 chain id and re-checksummed owners wrongly; explicit
  `(a) => getAddress(a)` callbacks now. Also the fee-recipient correction.
- `df8c6a70e` — `getContractFactory` must bind the `DEPLOYER_KEY_FILE`
  wallet explicitly or the factory runs on a bare provider.
- `c0d1cf731` — `executeTransaction` was submitted from a signing kit;
  `signAndExecute` now takes an `executor` kit bound to the deployed
  `safeAddress` so the funded account (signer1) can pay gas without signing.

### Operational note for future Sepolia runs

The public RPC is load-balanced and serves stale reads right after a
receipt resolves — both `safe-create`'s and `safe-exec`'s immediate
read-backs raced a lagging backend and had to be re-queried seconds later.
Treat a `0x`-returning read right after `waitForTransactionReceipt` as a
lag, not as a failed deployment; verify the receipt status first.

## Rehearsal run 2026-10-16 (hardened script)

Second Sepolia run, this time against the post-BR-11 hardened
`deploy-bridge.js` on `main` (`58fba9413`), executed on the IDE host per the
runbook (keys never copied to a node). Operator decision 16 Oct: "Run Sepolia
work now". Same throwaway signer set as the 13 Oct run; signer1 balance before
≈ 0.044 Sepolia ETH, after ≈ 0.0435 (the console "Balance" line read a stale
backend — trust the receipt gas, not that line).

- **B1 reused the existing Safe.** `safe-create.js` refused with "Safe already
  deployed" — the deterministic 2-of-3 Safe for these owners + the default
  salt nonce is the 13 Oct one
  (`0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7`). A second run does not need a
  new Safe; if one is ever wanted, `deploySafe` needs a `saltNonce` override.
- **B2** deployed a fresh bridge with the hardened script:

| step | tx hash | block | gas used |
|---|---|---|---|
| bridge deploy (`create`) | `0xeedd1b4420d565ae3d489b12100f93c415591e6288ee333382e6fc12c43e89f1` | 11926614 | 17,717,009 |
| Safe `execTransaction` — `setFeeRecipient(signer1)`, signed by signer2+signer3, submitted by signer1 | `0xfdad7d9de39a81a098b61555238a0ec5f67ce49a4d382b6a0f79bff12634d0fa` | 11926621 | 85,852 |

- Bridge: `0xfbDd3Dc5ded99477D6bC0c2E267cE619B081e3e0` — B3 read-back
  `{"verdict":"OK"}`: owner = Safe, `paused = true`, feeRecipient = signer3,
  `requestCounter = 0`; the deployment record went to
  `/tmp/rehearsal-deployments-sepolia.json`, never
  `deployments-bridge-sepolia.json`.
- B4 negative checks unchanged: single-signature refused ("There is 1
  signature missing"), direct EOA `setFeeRecipient` reverted `onlyOwner`;
  after the 2-of-3 execution feeRecipient read back as signer1, owner and
  paused asserted.
- The hardened guards were exercised for real: `BRIDGE_REQUIRE_CHAIN_ID` and
  `BRIDGE_DEPLOY_RECORD` are mandatory once `DEPLOYER_KEY_FILE` is set, and
  the fee-recipient-must-differ check passed with signer3.

### Run-2 notes for the next Sepolia run

- The IDE host has no system `node`; a `nodeenv` (`~/.local/nodeenv`, node
  24.22) plus `git archive HEAD contracts | tar -x` + `npm ci` was enough.
- Balance displays from the load-balanced public RPC can lag badly (it
  reported 0.18 ETH before the deploy and 0.044 after — the higher figure
  was a stale backend). Check balances by receipt or a second endpoint.
- **Sequential Safe execs need a Safe-nonce pin.** Back-to-back
  `signAndExecute` calls read `Safe.getNonce()` from a stale replica and
  sign against an already-consumed nonce — `execTransaction` reverts
  (seen on the validator execs 16 Oct: first exec landed, the next
  reverted until the nonce was pinned). Read `kits[0].getNonce()` once,
  pass it as `expectedNonce` so the built-in poll waits for a fresh
  replica, and only then sign and submit.

## Activation + deposit/withdraw run 2026-10-16

Operator ("convert all tasks to testnet") — the run-2 bridge
(`0xfbDd3Dc5ded99477D6bC0c2E267cE619B081e3e0`) was activated end-to-end on
Sepolia with the repo's own `AIToken.sol` as the named token (deployed
fresh for the run, 1000 AIT to signer1 — not a "real" token, and the
rehearsal AIT symbol is unconnected to any AITBC-side asset).

| step | tx hash | block |
|---|---|---|
| AIToken deploy (signer1) | `0x55b80cd9bf5a64958b6ed28ace1e2bf733ddc23f81e444d7077016c05d88805d` | — |
| Safe `addSupportedToken(0x87fC…, 1M limit, 100bps, no whitelist)` | `0x7d5f6e38a298fd244a880910d423901a0503a81765ab4a1d35bfe3f5a9451ba4` | 11926795 |
| Safe `unpause()` | `0xde61076b5aafcb8180369f0f7f2988163b9ea53d65801c1dc344d8f9d0a02ad1` | 11926796 |
| `initiateBridge` 10 AIT → request 1 | `0x85637d367538ce07789b0779ae3fb2aecbef939f37fd8720aec44daf177dc89f` | 11926802 |
| `confirmBridge` signer1/2/3 | `0x50b651…` / `0x32900e…` / `0xaddaee…` | 11926805–08 |
| Safe `emergencyWithdraw` → 10 AIT to Safe | `0xbed1b36ecf268d8aa9cf64a058c3d5deb08a80ebc669cebc61be4f6e2df83869` | 11926810 |

- Token: `0x87fCf1bB267Bd4d56539b22f4e44137dCF71423A`, 1% fee —
  0.1 AIT landed at feeRecipient, 10 AIT locked in the bridge, request 1
  reached CONFIRMED at 3/3 validator confirmations (MIN_CONFIRMATIONS
  applies — source chain 11155111 has no chain entry).
- `completeBridge` was unreachable on a single chain by construction at
  rehearsal time: `initiateBridge` forbids same-chain targets while
  `completeBridge` required `block.chainid == targetChainId` — the bug
  later fixed by #3565, which replaced it with source-side
  quorum-attested `markReleased` and gated the CONFIRMED-expiry refund
  behind a not-released quorum. The withdraw leg was proven via
  `emergencyWithdraw` through the Safe instead — funds recovered.
- Stale-RPC strike again: `initiateBridge`'s estimateGas read the
  allowance before the approve receipt had indexed on that backend and
  reverted `ERC20: insufficient allowance`. Poll the precondition
  (allowance) before submitting, same class of fix as `expectedNonce`.
- The bridge is left **unpaused** on Sepolia with token support active —
  that is the standing testnet state, not a pause drill.
