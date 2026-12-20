# Local testnet example

A four-validator AITBC mesh on a single host, for trying the chain without
touching a real deployment. One `up.sh` builds an Incus image, generates
throwaway keys and a fresh genesis, starts the validators, and smoke-tests
convergence.

```
hub          BLOCKCHAIN_MODE=hub       validator + island hub
follower-1   BLOCKCHAIN_MODE=follower  validator
follower-2   BLOCKCHAIN_MODE=follower  validator
follower-3   BLOCKCHAIN_MODE=follower  validator
```

Every node holds a key in `VALIDATOR_SET` and runs multi-validator consensus
— "follower" is the island role, not a consensus exclusion.

## Requirements

- Incus (`incus` CLI) with permission to create projects, networks,
  images, instances and storage volumes — the `incus` group or an
  equivalent admin/project grant. System containers (not VMs).
- ~6 GB free disk for the image + root disks, a few GB RAM while running
- The mesh gets its own Incus project (`aitbc-lt`), bridge (`aitbc-ltbr0`,
  `10.103.8.0/24`, NAT for provisioning egress) and storage volume
  (`aitbc-lt-config`) — nothing touches other Incus projects or
  sandboxes on the host.

The image is Debian 13's Python 3.13.5 because `requirements.txt` marks
every dependency `python_full_version == "3.13.5"` — that is the interpreter
the repo's lock file targets.

## Quickstart

```bash
cd examples/local-testnet
./up.sh        # ensure infra + build image + seed + start + smoke check
./check.sh     # re-run the smoke check any time
./down.sh      # stop and delete ALL instances and the config volume (chain state + keys)
./down.sh --purge   # also remove the image, bridge and project
```

`up.sh` blocks until every validator reports ready, has sealed at least
one block, **and all four report the same head hash** — identical hashes
are the convergence proof; matching heights alone are not. Typically one
to three minutes after the instances start (the image build adds several
more on first run: apt + repo clone + venv).
Watch boot progress with
`incus --project aitbc-lt exec hub -- journalctl -u aitbc-local-node -f`.

Once up, each validator's RPC answers on loopback:

| node        | host port | RPC endpoint                    |
| ----------- | --------- | ------------------------------- |
| hub         | 8202      | `http://127.0.0.1:8202/rpc/...` |
| follower-1  | 8203      | `http://127.0.0.1:8203/rpc/...` |
| follower-2  | 8204      | `http://127.0.0.1:8204/rpc/...` |
| follower-3  | 8205      | `http://127.0.0.1:8205/rpc/...` |

Ports are `proxy` devices bound to `127.0.0.1` only — nothing is exposed to
your LAN. To publish one, edit the `connect`/`listen` of the instance's
`rpc` device (`incus --project aitbc-lt config device set <node> rpc
listen=tcp:0.0.0.0:<port>`).

## How it maps onto Incus

- **Project** `aitbc-lt` isolates the mesh; instance names `hub`,
  `follower-1..3` resolve to each other through the Incus DNS on the
  bridge — gossip/sync peer URLs use bare names, never IPs or localhost.
- **Bridge** `aitbc-ltbr0` (`10.103.8.0/24`) gives each validator a static
  IP and NAT egress for the provisioning step (apt, git clone, pip).
- **Image** `aitbc-local-testnet` is published once from a template
  instance (`aitbc-lt-tpl`) after `provision.sh` installs Debian 13 +
  Python 3.13.5 + the repo at `AITBC_REF` + the pinned venv and enables
  `aitbc-local-node.service`. `.image-ref` records the ref the image was
  built from; change `AITBC_REF`/`AITBC_REPO_URL` and `up.sh` rebuilds.
- **Config volume** `aitbc-lt-config` (storage volume on `INCUS_POOL`,
  default `local`) is mounted at `/etc/aitbc-local` in every instance —
  genesis, env files, `accounts.json`. `seed.py` runs inside the template
  before publish and again via `hub` on reuse runs; it is idempotent and
  refuses a `CHAIN_ID` mismatch against an already-seeded volume.
- **Data** lives in each instance's root disk (`/var/lib/aitbc`) — it
  survives `incus stop`/`start`, and `down.sh` deletes the instances,
  which is the only supported wipe.

## Knobs

All are environment variables read by `up.sh`; set them on the invocation:

| variable             | default                              | effect                                  |
| -------------------- | ------------------------------------ | --------------------------------------- |
| `CHAIN_ID`           | `aitbc-local-1`                      | chain id baked into genesis and envs    |
| `AITBC_REF`          | `main`                               | git ref the image clones                |
| `AITBC_REPO_URL`     | `https://github.com/oib/AITBC.git`   | git remote the image clones             |
| `INCUS_PROJECT`      | `aitbc-lt`                           | incus project for the mesh              |
| `INCUS_BRIDGE`       | `aitbc-ltbr0`                        | dedicated bridge                        |
| `BRIDGE_SUBNET`      | `10.103.8.0/24`                      | bridge subnet (gw = first address)      |
| `INCUS_POOL`         | `local`                              | storage pool for disks + config volume  |
| `IMAGE_ALIAS`        | `aitbc-local-testnet`                | published image alias                   |
| `INCUS`              | `incus`                              | incus binary path (path only — no args; project is `INCUS_PROJECT`)|
| `HUB_RPC_PORT`       | `8202`                               | host port for the hub RPC               |
| `FOLLOWER_1_RPC_PORT`| `8203`                               | host port for follower-1 RPC            |
| `FOLLOWER_2_RPC_PORT`| `8204`                               | host port for follower-2 RPC            |
| `FOLLOWER_3_RPC_PORT`| `8205`                               | host port for follower-3 RPC            |
| `CHECK_TIMEOUT`      | `600`                                | smoke-check deadline in seconds         |

`AITBC_REF` accepts a branch, tag, or commit sha — useful for exercising a
specific release or a pull request before it merges. Changing it (or
`AITBC_REPO_URL`) makes `up.sh` rebuild the image; existing instances keep
their old rootfs until `down.sh` + `up.sh` recreates them.

`provision.sh` is safe to re-run inside an instance — including after a
failed run: it wipes and re-clones `/opt/aitbc` from scratch each time
(runtime state lives in `/var/lib/aitbc` and the config volume, never in
the checkout).

## Files

| file            | role                                                              |
| --------------- | ----------------------------------------------------------------- |
| `provision.sh`  | runs inside the template instance: apt deps, repo clone, venv, systemd unit |
| `seed.py`       | throwaway keys, genesis build, per-node env rendering             |
| `node-start.sh` | per-instance supervisor (redis + node + RPC, unit env order)      |
| `up.sh`         | incus project/bridge/profile/image/volume orchestration + smoke   |
| `check.sh`      | readiness + sealed-block + identical-head-hash convergence check   |
| `down.sh`       | deletes instances + config volume — destroys state **and** keys   |

## How it maps to a real deployment

The example deliberately reuses the production wiring rather than inventing
a test-only path:

- Each validator runs the same two processes as the systemd units
  `apps/blockchain-node/aitbc-blockchain-node.service` (block production,
  `python -m aitbc_chain.main`) and
  `apps/blockchain-node/aitbc-blockchain-rpc.service` (HTTP/gossip API,
  `scripts/run-rpc.sh` → uvicorn). `node-start.sh` is driven by a real
  systemd unit (`aitbc-local-node.service`, `Restart=always`) and sources
  the same env files in the same order; the RPC process never sees
  `validator-secrets.env`, exactly like the units.
- Genesis is built by `scripts/genesis/build-genesis.py --scratch` — the
  same builder operators use — then copied byte-identical to every node.
- The env set in `seed.py` is the minimal proven mesh configuration:
  multi-validator consensus, mesh gossip over the RPC websocket, database
  mempool, sync manager. Scenario pins (bridge, escrow, state-transition
  gates) are deliberately absent.

See [docs/ops/local-testnet-ops-patterns.md](../../docs/ops/local-testnet-ops-patterns.md)
for the operational lessons this example encodes — dead-rule checking,
boot-readiness gates, convergence-over-hope smoke tests, and genesis
immutability.

## Security notes

- Every key is generated fresh per mesh **after** the config volume is
  wiped, and lives only inside the Incus project (config volume + instance
  root disks). `down.sh` destroys them.
- Never send real value to these accounts; there is no faucet and no reason
  to.
- `accounts.json` inside the config volume lists public addresses only —
  private keys stay in the per-node `validator-secrets.env` files.
- Inspect seeded material with
  `incus --project aitbc-lt exec hub -- cat /etc/aitbc-local/accounts.json`.
- The published image contains the repo clone and venv but **no** key
  material — `seed.py` writes only into the separate config volume.

## Troubleshooting

- **`/ready` never comes up**: application logs are files, not stdout —
  `incus --project aitbc-lt exec hub -- tail -f /var/log/aitbc/blockchain-node/blockchain-node.log`
  (and `blockchain-rpc/` for the API side), or
  `journalctl -u aitbc-local-node` inside the instance. Common causes:
  port collision on the host proxy ports (change the `*_RPC_PORT` vars),
  or a stale volume from an older `CHAIN_ID` (`./down.sh` first).
- **Seed fails**: it needs the repo's pinned Python 3.13.5 — `provision.sh`
  asserts this at image build time, so a seed failure is usually a git
  fetch problem (`AITBC_REPO_URL`/`AITBC_REF`).
- **Blocks not sealing**: `check.sh` prints per-node heights and head
  hashes; if heights stall at 0, check `journalctl -u aitbc-local-node`
  for attestation or gossip errors — the validators must resolve each
  other by instance name on `aitbc-ltbr0`, which Incus DNS does
  automatically. `Not a validator` handshake rejections mean the nodes
  loaded different validator sets — only `./down.sh` + `./up.sh`
  reseeds. If heights advance but `check.sh` reports diverging head
  hashes, the mesh is forked (mixed genesis or split validator sets) —
  same fix: `./down.sh` + `./up.sh` for a fresh seed.
- **Stale code after `AITBC_REF` moves**: the image clones inside the
  build, so bumping the ref rebuilds — but *existing instances keep their
  old rootfs* until recreated. For a code change, `./down.sh && ./up.sh`;
  the config volume survives only if you don't run `down.sh` (it deletes
  the volume too — full reset is the supported path for new keys anyway).
