#!/usr/bin/env python3
"""Seed the local-testnet config volume: keys, genesis, per-node env files.

Runs once as the ``seed`` compose service, inside the same image as the
validators. Writes into ``$AITBC_EXAMPLE_ENVDIR`` (default
``/etc/aitbc-local``):

    genesis.json            byte-identical genesis document for all nodes
    accounts.json           public account directory (addresses only)
    env/<node>/*.env        per-node env files mirroring the systemd
                            EnvironmentFile layout of
                            apps/blockchain-node/aitbc-blockchain-*.service

Everything generated here is throwaway: fresh secp256k1 keys per ``up.sh``
run, stored only in the compose volume, destroyed by ``down.sh -v``.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ENVDIR = Path(os.environ.get("AITBC_EXAMPLE_ENVDIR", "/etc/aitbc-local"))
# compose.yaml feeds the host's CHAIN_ID knob through SEED_CHAIN_ID: under
# podman-compose an `environment:` entry that interpolates a variable of the
# same name resolves to its own raw text and stays literal. CHAIN_ID is kept
# as a fallback for manual runs.
CHAIN_ID = os.environ.get("SEED_CHAIN_ID") or os.environ.get("CHAIN_ID") or "aitbc-local-1"

sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "apps" / "blockchain-node" / "src"))

from aitbc.crypto import derive_ethereum_address, generate_ethereum_private_key  # noqa: E402
from aitbc_chain.state.state_transition import _BOND_BURN_ADDRESS, _BOND_ESCROW_ADDRESS  # noqa: E402

# (node name, BLOCKCHAIN_MODE, peer RPC used for sync fallbacks).
# The first node is the mesh hub; the rest join it as followers. Every node
# still carries a validator key and sits in VALIDATOR_SET — "follower" here
# is the island role, not a consensus exclusion.
NODES = [
    ("hub", "hub", "http://follower-1:8202"),
    ("follower-1", "follower", "http://hub:8202"),
    ("follower-2", "follower", "http://hub:8202"),
    ("follower-3", "follower", "http://hub:8202"),
]
NODE_NAMES = [name for name, _, _ in NODES]

AUTHORITY_PARAMS = (
    "governance_executors",
    "escrow_settlement_authority",
    "escrow_fee_recipient",
    "bond_slash_authority",
    "bridge_release_authority",
)

# Base-unit balances (the chain's smallest unit). Sized so every account can
# transact; the treasury holds the bulk allocation.
BALANCES = {
    "treasury": 360_000_000_000,
    "authority": 1_800_000_000,
    "user": 7_200_000_000,
}
VALIDATOR_BALANCE = 1_800_000_000


def new_keypair() -> dict[str, str]:
    """Fresh secp256k1 keypair; private key stored as bare 64-char hex."""
    priv = generate_ethereum_private_key()
    priv = priv[2:] if priv.startswith("0x") else priv
    return {"address": derive_ethereum_address(priv), "key": priv}


def emit_env(path: Path, entries: list[tuple[str, str]]) -> None:
    """Write a systemd-EnvironmentFile-compatible KEY=VALUE file.

    Values containing JSON or whitespace are single-quoted, matching how the
    deployed env files carry VALIDATOR_SET/VALIDATOR_KEYS. No value emitted here
    contains a single quote.
    """
    lines = []
    for key, value in entries:
        if any(c in value for c in " \t'\"{}[],"):
            value = f"'{value}'"
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n")


def build_genesis(workdir: Path, manifest: dict, allocations: list, parameters: dict) -> Path:
    """Run scripts/genesis/build-genesis.py --scratch and return genesis.json."""
    inp = workdir / "gen-in"
    inp.mkdir(parents=True, exist_ok=True)
    (inp / "manifest.json").write_text(json.dumps(manifest))
    (inp / "allocations.json").write_text(json.dumps(allocations, indent=2))
    (inp / "parameters.json").write_text(json.dumps(parameters, indent=2))

    scratch = workdir / "scratch"
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{REPO}:{REPO / 'apps' / 'blockchain-node' / 'src'}"
    subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "genesis" / "build-genesis.py"),
            "--scratch",
            "--manifest",
            str(inp / "manifest.json"),
            "--allocations",
            str(inp / "allocations.json"),
            "--parameters",
            str(inp / "parameters.json"),
            "--data-dir",
            str(scratch),
        ],
        check=True,
        cwd=REPO,
        env=env,
    )
    genesis = scratch / "data" / CHAIN_ID / "genesis.json"
    if not genesis.is_file():
        raise SystemExit(f"genesis builder did not produce {genesis}")
    return genesis


def render_node_env(node_dir: Path, name: str, mode: str, peer_rpc: str, ctx: dict) -> None:
    """Write the six env files one validator consumes, per systemd unit."""
    node_dir.mkdir(parents=True, exist_ok=True)
    peers = ",".join(f"ws://{n}:8202/rpc/gossip/ws" for n in NODE_NAMES if n != name)
    validator = ctx["validators"][name]
    validator_set = json.dumps(ctx["validator_set"], separators=(",", ":"))
    trusted = "genesis," + ",".join(ctx["validator_addresses"])

    emit_env(
        node_dir / "blockchain.env",
        [
            ("CHAIN_ID", CHAIN_ID),
            ("SUPPORTED_CHAINS", CHAIN_ID),
            ("BLOCK_PRODUCTION_CHAINS", CHAIN_ID),
            ("BLOCKCHAIN_MODE", mode),
            ("GENESIS_WALLET_ADDRESS", ctx["treasury"]),
            ("MULTI_VALIDATOR_CONSENSUS_ENABLED", "true"),
            ("MULTI_VALIDATOR_MIN_ATTESTATIONS", "2"),
            ("MULTI_VALIDATOR_ATTESTATION_TIMEOUT_SECONDS", "15"),
            ("ATTESTATION_POST_QUORUM_LINGER_SECONDS", "2.0"),
            ("PBFT_CONSENSUS_ENABLED", "true"),
            ("PBFT_VIEW_CHANGE_TIMEOUT", "30"),
            ("VALIDATOR_SET", validator_set),
            ("TRUSTED_PROPOSERS", trusted),
            ("ENABLE_BLOCK_PRODUCTION", "true"),
            ("BLOCK_TIME_SECONDS", "10"),
            ("MAX_EMPTY_BLOCK_INTERVAL", "60"),
            ("GOSSIP_BACKEND", "mesh"),
            ("GOSSIP_BROADCAST_URL", "redis://127.0.0.1:6379"),
            ("GOSSIP_MESH_PEER_URLS", peers),
            ("SYNC_MANAGER_ENABLED", "true"),
            ("SYNC_STATE_ROOT_VALIDATION_ENABLED", "true"),
            ("SYNC_VALIDATE_SIGNATURES", "true"),
            ("AUTO_SYNC_ENABLED", "true"),
            ("AUTO_SYNC_THRESHOLD", "0"),
            ("STATE_SYNC_MAX_GAP", "-1"),
            ("SUBSCRIPTION_ENABLED", "true"),
            ("SUBSCRIPTION_TRANSPORT", "websocket"),
            ("BLOCK_SCOPED_PREREGISTERED_TRANSACTIONS", "true"),
            ("MEMPOOL_BACKEND", "database"),
            ("MEMPOOL_DB_URL", f"sqlite:////var/lib/aitbc/data/{CHAIN_ID}/chain.db"),
            ("RPC_BIND_HOST", "0.0.0.0"),
            ("RPC_BIND_PORT", "8202"),
            ("P2P_BIND_HOST", "0.0.0.0"),
            ("P2P_BIND_PORT", "8200"),
            ("DEFAULT_PEER_RPC_URL", peer_rpc),
            ("HUB_RPC_URL", peer_rpc),
            ("HUB_BLOCKCHAIN_RPC_URL", peer_rpc),
            ("HUB_DISCOVERY_URL", "http://hub"),
            ("AITBC_SYNC_SOURCE", peer_rpc),
            ("AITBC_SYNC_IMPORT_URL", peer_rpc),
            ("REDIS_URL", "redis://127.0.0.1:6379"),
        ],
    )
    node_env = [("NODE_ID", name), ("P2P_NODE_ID", name)]
    emit_env(node_dir / "node.env", node_env)
    emit_env(node_dir / "aitbc-blockchain-node.env", node_env)
    emit_env(
        node_dir / "validator-secrets.env",
        [
            ("VALIDATOR_KEYS", json.dumps({validator["address"]: validator["key"]}, separators=(",", ":"))),
            ("PROPOSER_ID", validator["address"]),
            ("PROPOSER_KEY", validator["key"]),
        ],
    )
    emit_env(
        node_dir / "blockchain-secrets.env",
        [
            ("BLOCKCHAIN_RPC_API_KEY", ctx["rpc_key"]),
            ("BLOCKCHAIN_RPC_SETTLEMENT_API_KEY", ctx["settlement_key"]),
        ],
    )
    emit_env(
        node_dir / "aitbc-blockchain-rpc.env",
        [
            ("GOSSIP_BACKEND", "redis"),
            ("GOSSIP_BROADCAST_URL", "redis://127.0.0.1:6379"),
            ("RPC_BIND_HOST", "0.0.0.0"),
            ("RPC_BIND_PORT", "8202"),
            ("BLOCKCHAIN_RPC_API_KEY", ctx["rpc_key"]),
            ("ENABLE_BLOCK_PRODUCTION", "false"),
            ("PROPOSER_ID", validator["address"]),
            ("BLOCKCHAIN_RPC_SETTLEMENT_API_KEY", ctx["settlement_key"]),
        ],
    )


def _existing_chain_id() -> str | None:
    env_file = ENVDIR / "env" / NODE_NAMES[0] / "blockchain.env"
    if not env_file.is_file():
        return None
    for line in env_file.read_text().splitlines():
        if line.startswith("CHAIN_ID="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return None


def main() -> None:
    # Idempotent: compose runners disagree on whether a
    # service_completed_successfully dependency may start the one-shot more
    # than once, and `up` re-runs must not regenerate keys — a second pass
    # would overwrite env files and genesis under live validators and split
    # the mesh onto different validator sets. A populated config volume is
    # the seed; `down.sh -v` is the only reset.
    if (ENVDIR / "genesis.json").is_file() and all((ENVDIR / "env" / name).is_dir() for name in NODE_NAMES):
        existing = _existing_chain_id()
        if existing and existing != CHAIN_ID:
            print(
                f"refused: config volume already seeded for chain_id={existing}, not {CHAIN_ID} — run ./down.sh first",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"already seeded chain_id={existing or CHAIN_ID} — leaving keys/genesis in place")
        return

    ENVDIR.mkdir(parents=True, exist_ok=True)

    keys = {name: new_keypair() for name in ("treasury", "authority", "user")}
    validators = {name: new_keypair() for name in NODE_NAMES}

    validator_set = [{"address": validators[n]["address"], "stake": "1000"} for n in NODE_NAMES]
    validator_addresses = [validators[n]["address"] for n in NODE_NAMES]

    allocations = [
        {"address": keys["treasury"]["address"], "balance": BALANCES["treasury"], "nonce": 0},
        {"address": keys["authority"]["address"], "balance": BALANCES["authority"], "nonce": 0},
        {"address": keys["user"]["address"], "balance": BALANCES["user"], "nonce": 0},
    ]
    allocations += [{"address": validators[n]["address"], "balance": VALIDATOR_BALANCE, "nonce": 0} for n in NODE_NAMES]
    # init_db pre-creates the bond escrow/burn accounts at balance 0 on an
    # empty chain, and the state root hashes every account row including
    # zero-balance ones. Genesis is authoritative, so the allocations must
    # name them explicitly — at 0 here; fund them if the mesh will run bond
    # flows. Imported from the repo so the addresses track the code.
    allocations += [
        {"address": _BOND_ESCROW_ADDRESS, "balance": 0, "nonce": 0},
        {"address": _BOND_BURN_ADDRESS, "balance": 0, "nonce": 0},
    ]
    parameters = dict.fromkeys(AUTHORITY_PARAMS, keys["authority"]["address"])

    with tempfile.TemporaryDirectory(prefix="aitbc-seed-") as td:
        genesis = build_genesis(Path(td), {"chain_id": CHAIN_ID}, allocations, parameters)
        shutil.copyfile(genesis, ENVDIR / "genesis.json")

    ctx = {
        "validators": validators,
        "validator_set": validator_set,
        "validator_addresses": validator_addresses,
        "treasury": keys["treasury"]["address"],
        "rpc_key": secrets.token_hex(32),
        "settlement_key": secrets.token_hex(32),
    }
    for name, mode, peer_rpc in NODES:
        render_node_env(ENVDIR / "env" / name, name, mode, peer_rpc, ctx)

    accounts = {}
    for name in ("treasury", "authority", "user"):
        accounts[name] = {"address": keys[name]["address"], "role": name}
    for n in NODE_NAMES:
        accounts[f"val-{n}"] = {"address": validators[n]["address"], "role": "validator"}
    (ENVDIR / "accounts.json").write_text(json.dumps(accounts, indent=2, sort_keys=True) + "\n")

    genesis_doc = json.loads((ENVDIR / "genesis.json").read_text())
    print(f"seeded chain_id={CHAIN_ID} nodes={len(NODE_NAMES)} genesis_hash={genesis_doc['genesis_hash']}")
    print(f"config volume: {ENVDIR}")


if __name__ == "__main__":
    main()
