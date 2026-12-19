# Local testnet example

A four-validator AITBC mesh on a single host, for trying the chain without
touching a real deployment. One `up.sh` builds a container image, generates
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

- Podman with a compose provider (`podman compose`) — the tested runtime —
  **or** Docker with the compose plugin (`docker compose` / `docker-compose`).
  `up.sh` prefers podman and picks a runner automatically; set `COMPOSE=...`
  to force one.
- ~4 GB free disk for the image, a few GB RAM while running
- Python 3 only for `check.sh`'s JSON parsing (any modern host has it)

The image pins Debian 13's Python 3.13.5 because `requirements.txt` marks
every dependency `python_full_version == "3.13.5"` — that is the interpreter
the repo's lock file targets.

## Quickstart

```bash
cd examples/local-testnet
./up.sh        # build + seed + start + smoke check
./check.sh     # re-run the smoke check any time
./down.sh      # stop and delete ALL volumes (chain state + keys)
```

`up.sh` blocks until every validator reports ready **and** has sealed at
least one block — typically one to three minutes after the containers start.
Watch boot progress with `$COMPOSE logs -f` (the runner is printed by
`up.sh`; with docker it is `docker compose logs -f hub follower-1 ...`).

Once up, each validator's RPC answers on loopback:

| node        | host port | RPC endpoint                    |
| ----------- | --------- | ------------------------------- |
| hub         | 8202      | `http://127.0.0.1:8202/rpc/...` |
| follower-1  | 8203      | `http://127.0.0.1:8203/rpc/...` |
| follower-2  | 8204      | `http://127.0.0.1:8204/rpc/...` |
| follower-3  | 8205      | `http://127.0.0.1:8205/rpc/...` |

Ports bind to `127.0.0.1` only — nothing is exposed to your LAN. To publish
one, edit the `ports:` entry in `compose.yaml` (drop the `127.0.0.1:` prefix).

## Knobs

All are environment variables read by `compose.yaml`; set them on the
`up.sh` invocation:

| variable             | default                              | effect                                  |
| -------------------- | ------------------------------------ | --------------------------------------- |
| `CHAIN_ID`           | `aitbc-local-1`                      | chain id baked into genesis and envs    |
| `AITBC_REF`          | `main`                               | git ref the image clones                |
| `AITBC_REPO_URL`     | `https://github.com/oib/AITBC.git`   | git remote the image clones             |
| `HUB_RPC_PORT`       | `8202`                               | host port for the hub RPC               |
| `FOLLOWER_1_RPC_PORT`| `8203`                               | host port for follower-1 RPC            |
| `FOLLOWER_2_RPC_PORT`| `8204`                               | host port for follower-2 RPC            |
| `FOLLOWER_3_RPC_PORT`| `8205`                               | host port for follower-3 RPC            |
| `CHECK_TIMEOUT`      | `600`                                | smoke-check deadline in seconds         |

`AITBC_REF` accepts a branch, tag, or commit sha — useful for exercising a
specific release or a pull request before it merges.

## Files

| file            | role                                                        |
| --------------- | ----------------------------------------------------------- |
| `Dockerfile`    | Debian 13 + repo clone at `AITBC_REF` + pinned venv         |
| `compose.yaml`  | seed one-shot + four validators, volumes, port mappings     |
| `seed.py`       | throwaway keys, genesis build, per-node env rendering       |
| `node-start.sh` | per-container supervisor (redis + node + RPC, unit env order) |
| `up.sh`         | compose runner detection, build, up, smoke                  |
| `check.sh`      | readiness + sealed-block convergence check                  |
| `down.sh`       | `compose down -v` — destroys state **and** keys             |

## How it maps to a real deployment

The example deliberately reuses the production wiring rather than inventing
a test-only path:

- Each validator runs the same two processes as the systemd units
  `apps/blockchain-node/aitbc-blockchain-node.service` (block production,
  `python -m aitbc_chain.main`) and
  `apps/blockchain-node/aitbc-blockchain-rpc.service` (HTTP/gossip API,
  `scripts/run-rpc.sh` → uvicorn). `node-start.sh` sources the same env
  files in the same order; the RPC process never sees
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

- Every key is generated fresh per `up.sh` run **after** volumes are wiped,
  and lives only inside the compose volumes. `down.sh` destroys them.
- Never send real value to these accounts; there is no faucet and no reason
  to.
- `accounts.json` inside the config volume lists public addresses only —
  private keys stay in the per-node `validator-secrets.env` files.
- Inspect seeded material with
  `$COMPOSE exec hub cat /etc/aitbc-local/accounts.json` (or `podman`/`docker`
  equivalents).

## Troubleshooting

- **`/ready` never comes up**: application logs are files, not stdout —
  `$COMPOSE exec hub tail -f /var/log/aitbc/blockchain-node/blockchain-node.log`
  (and `blockchain-rpc/` for the API side). Common causes: port collision on
  the host publish ports (change the `*_RPC_PORT` vars), or a stale volume
  from an older `CHAIN_ID` (`./down.sh` first).
- **Seed fails**: it needs the repo's pinned Python 3.13.5 — the Dockerfile
  asserts this at build time, so a seed failure is usually a git fetch
  problem (`AITBC_REPO_URL`/`AITBC_REF`).
- **Blocks not sealing**: `check.sh` prints per-node heights; if heights
  stall at 0, check `$COMPOSE logs` for attestation or gossip errors —
  the validators must resolve each other by service name on the compose
  network, which they do automatically. `Not a validator` handshake
  rejections mean the nodes loaded different validator sets — only
  `./down.sh` + `./up.sh` reseeds.
- **Stale code after `AITBC_REF` moves**: the image clones inside the
  build, and the clone layer caches on the fetch *command*, not on remote
  state — rebuilding after upstream advances can silently reuse the old
  checkout. Pin `AITBC_REF` to a commit sha for reproducibility, or force
  a fresh build (`podman builder prune` / `docker builder prune`, or
  `$COMPOSE build --no-cache` where supported) before `up`.
