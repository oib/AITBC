"""#4143 — setup.sh must give every node a unique NODE_ID.

``setup_node_identities`` in ``scripts/deployment/setup.sh`` wrote the
literal ``NODE_ID=aitbc`` into ``node.env`` whenever ``--node-id`` was not
passed (and the open-island example/minimal ``node.env`` branches did the
same). NODE_ID is the hub lease identity and outranks P2P_NODE_ID, so
every open-island follower seeded without ``--node-id`` shared one hub
lease.

The fix reuses the generated per-node ``P2P_NODE_ID``
(``node-<uuid>``) as NODE_ID when ``--node-id`` is absent, in all three
write paths, and ``validate-env.sh`` now refuses the shared literals
(``aitbc``, ``aitbc-follower``) so a stale or hand-copied file cannot
silently reintroduce the collision.

Tests drive the real ``setup_node_identities`` against scratch etc dirs
via ``AITBC_ETC_DIR``/``AITBC_ROOT`` overrides — never ``/etc``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_SH = REPO_ROOT / "scripts" / "deployment" / "setup.sh"
VALIDATE_SH = REPO_ROOT / "scripts" / "deployment" / "validate-env.sh"

BLOCKCHAIN_ENV = """\
CHAIN_ID=bc-2
RPC_BIND_PORT=8202
P2P_BIND_PORT=9000
ENABLE_BLOCK_PRODUCTION=false
PROPOSER_ID=0xE8948a556E8F2317d255b5d5021f2CECcBBd9CE2
"""


def _env_val(path: Path, key: str) -> str:
    for line in path.read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    return ""


def _seed(tmp_path: Path, name: str, shell_vars: str = ""):
    """Run setup_node_identities once against a scratch etc dir.

    ``shell_vars`` is bash assignments applied *after* sourcing — setup.sh
    initializes OPEN_ISLAND_HUB/NODE_ID to empty at source time, so env
    vars alone cannot reach the function.
    """
    etc_dir = tmp_path / name
    etc_dir.mkdir()
    env = {
        **os.environ,
        "AITBC_ROOT": str(REPO_ROOT),
        "AITBC_ETC_DIR": str(etc_dir),
    }
    script = f"""
        source {SETUP_SH}
        {shell_vars}
        setup_node_identities
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    return etc_dir


def test_minimal_branch_two_followers_get_distinct_node_ids(tmp_path):
    a = _seed(tmp_path, "a")
    b = _seed(tmp_path, "b")

    node_a = _env_val(a / "node.env", "NODE_ID")
    node_b = _env_val(b / "node.env", "NODE_ID")
    p2p_a = _env_val(a / "node.env", "P2P_NODE_ID")
    p2p_b = _env_val(b / "node.env", "P2P_NODE_ID")

    assert node_a and node_b and node_a != node_b
    assert node_a == p2p_a and node_b == p2p_b
    assert node_a.startswith("node-") and node_b.startswith("node-")
    for literal in ("aitbc", "aitbc-follower"):
        assert node_a != literal and node_b != literal


def test_open_island_branch_two_followers_get_distinct_node_ids(tmp_path):
    a = _seed(tmp_path, "a", 'OPEN_ISLAND_HUB="http://127.0.0.1:9"')
    b = _seed(tmp_path, "b", 'OPEN_ISLAND_HUB="http://127.0.0.1:9"')

    node_a = _env_val(a / "node.env", "NODE_ID")
    node_b = _env_val(b / "node.env", "NODE_ID")

    assert node_a and node_b and node_a != node_b
    assert node_a != "aitbc" and node_b != "aitbc"
    # The open-island hub URL must still land in node.env.
    assert _env_val(a / "node.env", "DEFAULT_PEER_RPC_URL") == "http://127.0.0.1:9"


def test_explicit_node_id_still_wins(tmp_path):
    etc = _seed(tmp_path, "a", 'NODE_ID="follower-alpha"')
    assert _env_val(etc / "node.env", "NODE_ID") == "follower-alpha"


def test_existing_node_id_preserved_on_rerun(tmp_path):
    etc = tmp_path / "a"
    etc.mkdir()
    (etc / "node.env").write_text("NODE_ID=my-node\n")
    _seed_into = {
        **os.environ,
        "AITBC_ROOT": str(REPO_ROOT),
        "AITBC_ETC_DIR": str(etc),
    }
    script = f"""
        source {SETUP_SH}
        setup_node_identities
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=_seed_into)
    assert result.returncode == 0, result.stderr
    assert _env_val(etc / "node.env", "NODE_ID") == "my-node"


def _run_validate(tmp_path: Path, node_env_body: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    bc = tmp_path / "blockchain.env"
    bc.write_text(BLOCKCHAIN_ENV)
    ne = tmp_path / "node.env"
    ne.write_text(node_env_body)
    env = dict(os.environ)
    env["BLOCKCHAIN_ENV_FILE"] = str(bc)
    env["NODE_ENV_FILE"] = str(ne)
    env["REPO_ROOT"] = str(REPO_ROOT)
    return subprocess.run(["bash", str(VALIDATE_SH)], capture_output=True, text=True, env=env)


def test_validate_env_refuses_shared_node_id_literals(tmp_path):
    for literal in ("aitbc", "aitbc-follower"):
        proc = _run_validate(tmp_path / literal, f"NODE_ID={literal}\nP2P_NODE_ID=node-x\n")
        assert proc.returncode != 0, f"NODE_ID={literal} passed validation"
        assert "shared default" in proc.stdout + proc.stderr


def test_validate_env_accepts_unique_node_id(tmp_path):
    proc = _run_validate(tmp_path, "NODE_ID=node-abc123\nP2P_NODE_ID=node-abc123\n")
    assert proc.returncode == 0, proc.stdout + proc.stderr
