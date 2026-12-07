#!/usr/bin/env python3
"""Materialize inherited ChainSettings keys into an island chain's env file.

#4440: ``ChainSettings`` reads ``/etc/aitbc/blockchain.env`` (the MAIN
chain's file) as its pydantic ``env_file`` unless ``AITBC_CHAIN_ENV_FILE``
overrides it. Island units pin that variable to
``/etc/aitbc/blockchain-island.env`` — but keys the island currently
inherits from the main file must first be written into the island file
explicitly, or they silently fall back to field defaults at the next
restart.

This script computes the difference: every ``ChainSettings`` field env
name present in the main ``blockchain.env`` but absent from every env
file the island units load. Dry-run by default; ``--apply`` appends the
missing ``KEY=value`` lines to the island env file.

Each proposed key needs operator review before ``--apply``: consensus
heights and PBFT gates are decisions for the island chain, not copies of
the main chain's values. The script preserves today's *effective* config;
it does not decide what the island *should* run.

Usage (on an island host, repo venv):

    PYTHONPATH=/opt/aitbc:/opt/aitbc/apps/blockchain-node/src \
        /opt/aitbc/venv/bin/python \
        scripts/utils/materialize-island-chain-env.py            # dry-run
    ... --apply                                               # write
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Env files the island units load via systemd EnvironmentFile= (values in
# any of them already reach the process environment, so they count as
# covered). %N differs per unit — both island unit env files are listed.
DEFAULT_ISLAND_ENVS = [
    "/etc/aitbc/blockchain-island.env",
    "/etc/aitbc/node-island.env",
    "/etc/aitbc/blockchain-secrets-island.env",
    "/etc/aitbc/validator-secrets-island.env",
    "/etc/aitbc/aitbc-blockchain-node-island.env",
    "/etc/aitbc/aitbc-blockchain-rpc-island.env",
]


def _env_keys(path: str) -> dict[str, str]:
    """Parse KEY=VALUE pairs; last definition wins (matches pydantic)."""
    out: dict[str, str] = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if key:
            out[key] = value.strip().strip('"').strip("'")
    return out


def chain_settings_env_names() -> set[str]:
    """Upper-cased env names for every ChainSettings field.

    Imports the real model so the field list cannot drift from the code.
    ``AITBC_CHAIN_ENV_FILE`` is neutralized first so the settings singleton
    built at import does not read the host's real env file.
    """
    import os

    os.environ.setdefault("AITBC_CHAIN_ENV_FILE", "")
    from aitbc_chain.config import ChainSettings

    return {name.upper() for name in ChainSettings.model_fields}


def compute_missing(
    main_env: dict[str, str],
    island_envs: list[dict[str, str]],
    out_env: dict[str, str],
    field_names: set[str],
) -> dict[str, str]:
    """ChainSettings keys the island inherits from the main env file."""
    covered: set[str] = set()
    for env in island_envs:
        covered.update(k.upper() for k in env)
    covered.update(k.upper() for k in out_env)
    return {key: value for key, value in main_env.items() if key.upper() in field_names and key.upper() not in covered}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--main-env", default="/etc/aitbc/blockchain.env")
    parser.add_argument(
        "--island-env",
        action="append",
        default=None,
        help="env file the island units load (repeatable); defaults cover the repo island units' EnvironmentFile list",
    )
    parser.add_argument("--out", default="/etc/aitbc/blockchain-island.env")
    parser.add_argument(
        "--field-names",
        default=None,
        help="comma-separated ChainSettings env names; skips the model import (tests / hosts without the venv)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="append missing keys to --out (default is dry-run)",
    )
    args = parser.parse_args()

    island_paths = args.island_env if args.island_env is not None else DEFAULT_ISLAND_ENVS
    field_names = (
        {n.strip().upper() for n in args.field_names.split(",") if n.strip()}
        if args.field_names
        else chain_settings_env_names()
    )

    main_env = _env_keys(args.main_env)
    island_envs = [_env_keys(p) for p in island_paths]
    out_env = _env_keys(args.out)
    missing = compute_missing(main_env, island_envs, out_env, field_names)

    if not missing:
        print(f"OK: no inherited ChainSettings keys — {args.out} is complete")
        return 0

    print(f"{len(missing)} ChainSettings key(s) inherited from {args.main_env}:")
    for key in sorted(missing, key=str.upper):
        print(f"  {key}={missing[key]}")
    print(
        "\nReview each value — consensus heights and PBFT gates are island "
        "decisions, not copies. Re-run with --apply to append them to "
        f"{args.out}."
    )
    if not args.apply:
        return 0

    with open(args.out, "a", encoding="utf-8") as fh:
        fh.write(f"\n# #4440: materialized from {args.main_env} — inherited ChainSettings keys\n")
        for key in sorted(missing, key=str.upper):
            fh.write(f"{key}={missing[key]}\n")
    print(f"appended {len(missing)} key(s) to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
