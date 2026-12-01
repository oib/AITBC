# zk-circuits

## Status

**experimental** — and specifically, **the trusted setup is development-only. These circuits
must not be used to carry value in their current state.** See [Trusted setup](#trusted-setup).

## Description

Zero-knowledge proof circuits written in Circom for ML inference verification, training verification, and receipt validation. Includes Groth16 verifier contracts and benchmarking.

## Node Type

hub, island

## GPU Required

no

## Service

No systemd service file

## Core Service

no

## Source

Circom circuits with Python compilation scripts

---

## Trusted setup

Recorded in response to V23-25, which found this undocumented. The honest answer is short:
**there was no ceremony.** What follows is what the committed artifacts actually contain,
read out of the `.zkey` files rather than reconstructed from memory.

| | |
|---|---|
| Powers of tau | `pot12_*.ptau` — a locally generated 2^12 phase 1, not a public ceremony transcript |
| Phase-2 contributions | One or two per circuit |
| Contributor identities | Historical placeholder names recorded in the keys: **`"1st Contributor Name"`**, `"2nd Contributor Name"`, `"Test Contributor"`, `"AITBC Phase1"` |
| Published transcripts | None |
| Attestations | None |
| Toxic waste handling | Not recorded |

These names were placeholders used by the old tooling, not authenticated contributor identities.

### What that means

A Groth16 proving key is forgeable by anyone holding the phase-2 secret from its setup. With
one contribution, from an unidentified party, with no transcript, the correct assumption is
that **the setup secret still exists and any party who has it can forge proofs that verify.**

That is why:

- A proving key whose own MPC section reports zero contributions is never loaded,
  including a `*_0000.zkey` and a file merely *named* `_0001` (V23-24, V23-91).
- Verification is off unless `COORDINATOR_ENABLE_ZK_VERIFICATION=true` (V23-24/V23-32).
- The status endpoint reports `"trusted_setup": "development-only"`, not `"completed"`.

Making these circuits production-grade needs a real multi-party ceremony with published
transcripts and named participants — a prerequisite, not a follow-up.

## Where the artifacts live

There are two copies of this circuit tree, and they are **not** mirrors of each other
(V23-26):

| Tree | Role |
|---|---|
| `apps/zk-circuits/` (here) | Where circuits are authored and compiled. Holds the `.circom` sources and the npm dependency manifest. |
| `apps/coordinator-api/src/coordinator_api/contexts/zk_applications/zk-circuits/` | Default runtime tree. |

The receipt circuits are `receipt_public` (the default) and `receipt_model`.
The old `receipt_simple` circuit is retired and is not in either tree.
The ML circuits are for offline experiments, not coordinator proving or verification.

`scripts/ci/check-zk-circuit-sync.sh` checks that the `.circom` sources match
across the two trees. Matching sources do not make independently generated
proving and verification keys interchangeable. Use a matching artifact set
from one tree; do not mix the workspace keys with the service keys.
`COORDINATOR_ZK_CIRCUITS_DIR` overrides the coordinator's default tree.

- `receipt_simple` was the *same circuit* in both trees (identical `.circom`, `.r1cs`,
  `.wasm`) with **different key material under identical filenames** — two independent
  `groth16 setup` runs, so a proof made with one tree's key did not verify against the
  other's verification key. The circuit and its keys have since been removed from both
  trees entirely.
- `modular_ml_components` and `ml_training_verification` **were** different circuits in each
  tree, and the `.zkey` files committed here were for a different circuit again:
  `circuit_0000/0001.zkey` are 741-variable keys, the shape of `receipt_simple`, sitting beside
  a 766-wire `modular_ml_components.r1cs`. They are not byte-identical to
  `receipt_simple_000*.zkey`, so they are a *separate* ceremony for that circuit kept under a
  generic name; nothing in the repository references them. They are left in place rather than
  deleted — key material cannot be regenerated identically once its entropy is gone — but they
  are not a key for anything in this directory that lacks one. As of V23-95 the ML sources are
  byte-identical across both trees; as of #3739 the key material is too — this tree's
  `.zkey`/`verification_key.json` files are byte-identical copies of the service tree's
  canonical keys (`build-circuits.sh` installs there only), never a second ceremony.

`tests/security/test_v2326_zk_artifacts.py` reads the binary headers and fails on both
classes of mismatch, and `tests/unit/test_v2395_zk_circuit_tree_parity.py` fails if the two
trees' ML sources or compiled artifacts stop matching — so the next divergence is caught by
the suite rather than in production.

To point the service at this tree instead of its in-package copy, set
`COORDINATOR_ZK_CIRCUITS_DIR`. Key material is byte-identical across both trees and the
parity test fails on a divergence — do not let that lapse, since a key swap silently
invalidates every proof made with the other tree's keys (#3739).

### This tree's two ML circuits were unsatisfiable (V23-94, fixed in V23-95)

`ml_training_verification.circom` and `modular_ml_components.circom` **here** could not produce
a proof for any input at all. Both validated the learning rate as

```circom
component lt1 = LessThan(252);   lt1.in[0] <== learning_rate;  lt1.in[1] <== 1;  lt1.out === 1;
component gt0 = GreaterThan(252); gt0.in[0] <== learning_rate; gt0.in[1] <== 0;  gt0.out === 1;
```

which asks for an integer strictly between 0 and 1. Both files were compiled with circom 2.1.9
and driven at `learning_rate` = 0, 1, 2, 10000 and 1000000; every combination was rejected, ten
for ten. The comparison has to be against a fixed-point scale, not against the literal `1`.

V23-94 fixed the service tree only, which left one circuit fixed and one not under the same
name. V23-95 ported the corrected sources here and re-ran the ceremony, so both trees now hold
the same fixed-point circuits: `Num2Bits(LR_BITS)` to bound the rate, `LessThan(LR_BITS)`
against `LR_SCALE`, and `IsZero()` refusing zero. The four unaudited near-copies
(`_clean`, `_simple`, `_v2`, `_working`) are deleted — nothing referenced any of them, `_clean`
and `_working` were byte-identical, and all four had a `LearningRateValidation` template
containing no constraints at all.

## Rebuilding the circuits

There was no way to do this until V23-94: the `.r1cs`, `.wasm`, `.zkey` and
`verification_key.json` files were committed with no script, no Makefile target and no
documented command, so editing a `.circom` had no route into what the service loads.

```bash
CIRCOM=/path/to/circom bash scripts/zk/build-circuits.sh                   # compile + report
CIRCOM=/path/to/circom bash scripts/zk/build-circuits.sh --install         # + .r1cs/.sym/.wasm
CIRCOM=/path/to/circom bash scripts/zk/build-circuits.sh --install --ceremony  # + new keys
```

Those default to the coordinator-api tree, the copy the service loads. To rebuild **this**
tree, override `CIRCUITS_DIR` — and `PTAU`, because `pot12_final.ptau` is gitignored here and
exists only in the service tree:

```bash
SVC=apps/coordinator-api/src/coordinator_api/contexts/zk_applications/zk-circuits
CIRCUITS_DIR=apps/zk-circuits PTAU=$SVC/pot12_final.ptau CIRCOM=/path/to/circom \
  bash scripts/zk/build-circuits.sh --install --ceremony
```

Keep the `.circom` sources in sync across both trees. The build uses an external
Circom 2.x binary (`CIRCOM` or `PATH`); `npm ci` in `apps/zk-circuits/` installs
`snarkjs` and `circomlib`, not Circom itself.

Both trees must be rebuilt from the same sources, or `tests/unit/test_v2395_zk_circuit_tree_parity.py`
fails — deliberately. The artifacts are byte-identical when the sources are, so a diff there
means one side was edited and not rebuilt. The same applies to key material: the ceremony
writes only into the service tree, and its `.zkey`/`verification_key.json` outputs are copied
into this tree — never re-run the ceremony per tree (#3739). The parity test covers the keys
too, so a silent key swap fails the suite.

`--install` updates compiled artifacts but does not update existing keys.
`--ceremony` replaces key material and invalidates compatibility with old
proofs and verification keys. The bundled setup is development-only.

The script also compiles the templates no `main` reaches, in a generated harness. circom only
compiles what is reachable from `main`, which is how `LossConstraint` sat in the tree containing
`diff_squared * (1 - diff_squared / tolerance_squared) === 0` — a division by a signal, which
circom refuses to compile. Nobody found out because nothing instantiated it.

## Installing snarkjs

`ZKProofService` proves and verifies by shelling out to `node`, and node resolves
`require()` from the directory of the script it is running — which for every one of those
call sites is a tempfile under `/tmp`. So the coordinator sets `NODE_PATH` to
**`apps/zk-circuits/node_modules`**, this directory's install, and nothing else on the box
will do: a global `npm install -g snarkjs` is not on the default require path either
(V23-91).

```bash
cd apps/zk-circuits
npm ci
```

`node_modules/` is gitignored, so a deployment that has never run this proves nothing —
the service logs an error at startup saying so. `COORDINATOR_SNARKJS_NODE_PATH` overrides
the location if snarkjs lives elsewhere.

The workspace has no npm ceremony scripts. The repository build script above handles the optional development-only key setup.

## Regenerating a verification key

Export a verification key from the usable proving key in the same artifact tree
as the circuit's WASM. For example, when the selected proving key is `_0001`:

```bash
snarkjs zkey export verificationkey <circuit>_0001.zkey <circuit>_js/verification_key.json
```

Before trusting any regenerated key, ask snarkjs rather than the filename:

```bash
snarkjs zkey verify <circuit>.r1cs pot12_final.ptau <circuit>_0001.zkey   # -> "ZKey Ok!"
```

That checks the key against its constraint system *and* its ceremony, which is what the
`_0001` suffix only claims. The coordinator makes the same distinction at load time by
reading the contribution count out of the zkey's own MPC section.

`scripts/zk/build-circuits.sh --ceremony` runs that command itself after every contribution,
for the same reason.

## Fixed-point inputs

The two ML training circuits take integers scaled by 10^6 (V23-94). A prime field has no
fractions, and the learning rate and the parameters have to carry the *same* scale for
`param_next = param - learning_rate * gradient` to be the exact update with no division:

| Input | Meaning | Range |
|---|---|---|
| `learning_rate` | millionths — `10000` is 0.01 | `0 < lr < 1000000`, enforced |
| `initial_parameters` | millionths — `10000000` is 10.0 | `0 <= v < 2^40`, enforced per epoch |
| `gradients` (modular only) | plain integers, one row per epoch | `0 <= v < 2^20`, enforced |

Gradients are deliberately unscaled: `learning_rate * gradient` then lands at 10^6 and matches
the parameters. Scaling them too would put the product at 10^12.

These circuits are available for offline experiments only. The coordinator does not expose them for proving or verification, and GET /v1/ml-zk/circuits returns an empty list.
