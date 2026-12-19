# Local testnet ops patterns

Operational patterns for disposable multi-validator meshes, distilled from
running throwaway chains on real infrastructure. The runnable companion is
[`examples/local-testnet/`](../../examples/local-testnet/) — a four-validator
Incus mesh that encodes every pattern below. The patterns are deliberately
generic: they apply whether the mesh is containers on one host, VMs on a
LAN, or a small test fleet.

## Convergence is the only success signal

A validator process can be alive, healthy, and producing nothing. Liveness
is not correctness. The only meaningful smoke check is **convergence**:

- every node reports ready, **and**
- every node reports a sealed head at or above the expected height, **and**
- the heights (and eventually the hashes) agree across nodes.

A mesh where three nodes converge and one silently stalls is a broken mesh,
not a mostly-working one. `check.sh` in the example fails if *any* node
lags **or the head hashes diverge** — matching heights are not convergence;
only one identical non-empty hash across every validator is.

## Poll with a deadline, never a fixed sleep

Consensus has real timing: block interval, attestation timeout, view-change
timeout, linger windows. A `sleep 60` either wastes minutes on a fast mesh
or flakes on a slow one. Poll the readiness and head endpoints on an
interval and fail on a deadline. The example uses a 10-minute default —
generous for four containers, still bounded.

## Boot-readiness gates beat restart loops

A supervisor `Restart=` policy is only safe when boot is **idempotent**. Two
consequences:

- Seed-once producers must complete before consumers start
  (ordered steps in `up.sh`, ordered units in systemd, or
  `depends_on: service_completed_successfully` in compose). Genesis must
  exist before first boot because `chain.db` freezes it.
- Every boot-time write must be if-absent, never overwrite: installing
  genesis, migrating state, rotating keys. A restart that rewrites
  immutable artifacts corrupts the node it was meant to heal.
- One-shot producers must be idempotent even when the orchestrator only
  promises to run them once: `up.sh` re-runs `seed.py` on every
  invocation, and any orchestrator can be re-run by hand. `seed.py` treats
  a populated config volume as done and refuses a mismatched `CHAIN_ID`
  rather than regenerating keys under live validators — any re-run that
  rewrites shared secrets splits the mesh onto different validator sets
  ("Not a validator" on every gossip handshake, consensus never reaches
  quorum).

Distinguish `/health` (process is up) from `/ready` (the node can serve).
Gate orchestration on the stricter one.

## Dead-rule checking

Configuration that looks bound but is not is worse than no configuration —
it launders intent. Before trusting a pin, verify the *effective* value in
the running process:

- **Env var case collisions.** systemd treats `ENABLE_BLOCK_PRODUCTION` and
  `enable_block_production` as different variables; pydantic-settings does
  not. A lowercase pin can silently lose to an uppercase one depending on
  read order. The RPC unit sets both spellings deliberately — replicate
  faithfully or verify which one wins.
- **`%N.env` expansion** only happens inside systemd units; the same file
  name means nothing to a plain shell.
- **`EnvironmentFile=` does not strip inline `#` comments** — a trailing
  comment becomes part of the value. Annotate env files on their own line.
- **Missing env files are silently ignored** (`EnvironmentFile=-`), so a
  typo'd filename produces a boot with defaults, not an error.
- **Settings are read once at import.** A value verified in a file but set
  after process start is not in effect.
- **Launcher env knobs are not process env.** Values passed via
  `incus exec --env`, unit `Environment=`, or a compose `environment:`
  entry reach different audiences — a knob verified in the launch command
  is not necessarily set inside the running process, and compose-style
  `${VAR}` interpolation has its own traps. Verify the *effective* env
  inside the instance (`incus exec … env`, `systemctl show -p
  Environment`), not the orchestration file or the launch script.

When an example pins an unusual value, the pin should trace to a consumer.
Every unexplained line is a claim someone must re-verify on the next
upgrade.

## Vacuous-truth epistemics

Checks that pass on an empty mesh prove nothing:

- Zero validators "converge" perfectly — there is nothing to disagree with.
- One node in "consensus" mode proves nothing about multi-validator paths.
- A smoke that only queries one node cannot detect a partitioned peer.

Assert on the artifact, not the intention: count the witnesses (N nodes
reporting), require agreement (same height, same hash direction), and treat
"all green" on fewer nodes than expected as a failure, not a pass.

## Genesis immutability

- `chain.db` existing freezes genesis. Rebuilding means wiping state
  directories — never editing files beside a live database.
- Genesis must be **byte-identical** on every validator. Build it once and
  distribute the file; never regenerate per node — the timestamp inside
  changes `genesis_hash` and the chain refuses to agree with itself.
- Builders enforce this: `build-genesis.py --scratch` refuses output under
  live prefixes (`/var/lib/aitbc`, `/etc/aitbc`, `/root`). Respect the
  boundary — build in scratch, then copy the artifact to its destination.
- **Genesis is authoritative over pre-seeded rows.** `init_db` creates
  system accounts (bond escrow/burn) at balance 0 before genesis seeding
  runs, and the state root hashes *every* account row — zero-balance ones
  included. If the allocations do not name those addresses, the locally
  computed root diverges from block 0's claim and every proposer refuses
  "parent state mismatch at height 0" forever. The fix is in the genesis
  inputs, not the code: allocations must cover every account row the
  bootstrap path can create. When seeding a fresh mesh, diff the account
  table after first boot against the allocation set — they must be equal.

## Secret scoping

Know which secrets are mesh-wide, per-node, or public:

- **Mesh-wide shared**: the RPC API key and settlement key — every node
  must present the same credential to subscribe and attest.
- **Per-node**: `VALIDATOR_KEYS`/`PROPOSER_KEY` — each node holds only its
  own key; the RPC service deliberately never sees it.
- **Public**: addresses, the validator set, the genesis document — safe to
  publish, needed by joiners.

Generate throwaway keys at seed time, keep them in volumes, and make
teardown destroy them. A stopped mesh still holds live-looking secrets on
disk; `down.sh` is part of the test, not an afterthought.

## Mesh-internal addressing

Peer URLs must resolve **inside the mesh namespace** — container network
aliases or hostnames, VM hostnames, container IPs — never host `localhost`
or LAN IPs. `localhost` inside a container is the container itself; this is
the classic mesh killer. Published host ports are for humans and smoke
checks; gossip, sync, and attestation must not depend on them.

## Minimal-env discipline

Start from the smallest env set that boots, and add pins only when a
failure demands them. Larger test meshes accumulate scenario-specific pins
(bridge gates, state-transition heights, escrow sweeps) that exist to
exercise particular flows — copying them into a generic testnet imports
requirements nobody asked for. Each line in `seed.py` traces to a consumer
in `aitbc_chain` config or the consensus path; when upgrading, diff the env
surface against the config model, not against another mesh.

## Teardown is part of the test

A mesh you cannot tear down cleanly is a mesh you cannot reproduce. Volumes
hold chain state and key material; `down.sh` must remove both, and the real
reproducibility check is a second `up.sh` from empty volumes producing a
working mesh again — new keys, new genesis, same behavior.
