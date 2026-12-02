"""#3851 (MEM-ETHUTILS-LAZY-1): importing the touched ``aitbc_chain`` modules must
not pull ``eth_utils``/``eth_hash``.

``from eth_utils import keccak`` costs ~5-10MiB per process (the eth-hash backend
is the real weight), multiplied across the blockchain-node + rpc + rpc-island
units on every host. The imports are function-local now; the module-level
derived-address constants are precomputed literals so import stays light.
"""

import os
import subprocess
import sys

import pytest

# Every module this issue touched. The ``state_transition_*`` split modules
# (state_transition_bond, state_transition_escrow, …) are reached through their
# ``state_transition`` facade — the submodules must be imported via the facade
# first (their docstrings require it; a direct import is circular), so the
# facade entry below covers them.
_MODULES = [
    "aitbc_chain.database",
    "aitbc_chain.protocol_escrow",
    "aitbc_chain.rpc.escrow_routes",
    "aitbc_chain.rpc.agent_economics_auth",
    "aitbc_chain.state.state_transition",
    "aitbc_chain.state.liquidity",
    "aitbc_chain.cross_chain.bridge_validator",
    "aitbc_chain.contracts.guardian_contract",
    "aitbc_chain.contracts.agent_wallet_security",
    "aitbc_chain.rpc.dispute_resolution_service",
    # The whole RPC surface: every router the node units mount.
    "aitbc_chain.app",
]

# Modules whose keccak/to_checksum call sites now live inside functions.
# The subprocess imports each one and reports the first that leaves the heavy
# modules in ``sys.modules``.
_CHILD_CODE = """
import importlib
import sys

modules = [%r]
bad = []
for name in modules:
    importlib.import_module(name)
    for heavy in ("eth_utils", "eth_hash", "eth_keys"):
        if heavy in sys.modules:
            bad.append((name, heavy))
            break
if bad:
    print("eth stack pulled at import:", bad)
    sys.exit(1)
print("clean")
"""


@pytest.fixture(scope="module")
def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("AITBC_CHAIN_ENV_FILE", None)
    # aitbc_chain and the repo-root `aitbc` package resolve via pytest's
    # pythonpath ini, which a bare subprocess does not inherit — without
    # this the child dies on ModuleNotFoundError before the invariant runs.
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    src_dir = os.path.join(repo_root, "apps", "blockchain-node", "src")
    env["PYTHONPATH"] = os.pathsep.join([repo_root, src_dir] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return env


@pytest.mark.parametrize("module", _MODULES)
def test_module_import_does_not_pull_eth_utils(module: str, _child_env: dict[str, str]) -> None:
    """Each touched module imports without eth_utils/eth_hash/eth_keys loaded."""
    code = _CHILD_CODE % (module,)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_child_env,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    assert result.returncode == 0, f"{module}: {result.stdout}{result.stderr}"


def test_derived_address_literals_match_keccak() -> None:
    """The precomputed module-level address constants still equal the keccak
    derivation they replaced (#3851) — the literals are pinned, not trusted."""
    from eth_utils import keccak, to_checksum_address

    from aitbc_chain.protocol_escrow import (
        _BOUNTY_ESCROW_ADDRESS,
        _HTLC_ESCROW_ADDRESS,
        _STAKE_ESCROW_ADDRESS,
    )
    from aitbc_chain.state.state_transition import _BOND_BURN_ADDRESS, _BOND_ESCROW_ADDRESS

    def derived(label: bytes) -> str:
        return to_checksum_address("0x" + keccak(label).hex()[:40])

    assert _BOND_ESCROW_ADDRESS == derived(b"aitbc.bond.escrow")
    assert _BOND_BURN_ADDRESS == derived(b"aitbc.bond.burn")
    assert _STAKE_ESCROW_ADDRESS == derived(b"aitbc.stake.escrow")
    assert _BOUNTY_ESCROW_ADDRESS == derived(b"aitbc.bounty.escrow")
    assert _HTLC_ESCROW_ADDRESS == derived(b"aitbc.htlc.escrow")
