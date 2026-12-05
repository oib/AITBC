"""#4147 pin: deploy.sh configure_environment must produce a valid env.

``configure_environment`` copied ``examples/node.env.example`` — a file
that no longer exists — so ``node.env`` was never created, its
``<unique-uuid-here>`` substitutions matched nothing, and the
``blockchain.env`` it wrote kept the literal
``PROPOSER_ID=ait1<unique-proposer-id>`` with block production on.
``validate-env.sh`` existed but was called by nothing.

The fix falls back to the shipped ``node.env.open-island`` template,
generates unique ``NODE_ID``/``P2P_NODE_ID`` (``node-<uuid>``, the
setup.sh/#4143 convention) for missing or placeholder values, substitutes
a real ``PROPOSER_ID`` for the literal placeholder in files it just
created, and runs ``validate-env.sh`` before finishing.

Tests drive the real ``configure_environment`` against scratch etc/secrets
dirs with the real repo as ``REPO_ROOT`` — so the real templates and the
real validator run — never ``/etc``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEPLOY_SH = REPO / "scripts/deployment/deploy.sh"

NODE_ID_RE = re.compile(r"^NODE_ID=(\S+)$", re.M)
P2P_ID_RE = re.compile(r"^P2P_NODE_ID=(\S+)$", re.M)
PROPOSER_RE = re.compile(r"^PROPOSER_ID=(\S+)$", re.M)


def _env_val(path: Path, key: str) -> str:
    m = re.search(rf"^{key}=(\S+)$", path.read_text(), re.M)
    return m.group(1) if m else ""


def _configure(tmp_path: Path) -> tuple[subprocess.CompletedProcess, Path]:
    etc = tmp_path / "etc-aitbc"
    secrets = tmp_path / "run-secrets"
    script = f"""
        source {DEPLOY_SH}
        REPO_ROOT={REPO}
        AITBC_ETC_DIR={etc}
        AITBC_SECRETS_DIR={secrets}
        configure_environment
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    return result, etc


def test_node_env_created_from_shipped_template_with_unique_ids(tmp_path):
    result, etc = _configure(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr

    node_env = etc / "node.env"
    assert node_env.exists(), "node.env was not created"
    node_id = _env_val(node_env, "NODE_ID")
    p2p_id = _env_val(node_env, "P2P_NODE_ID")
    assert node_id.startswith("node-") and len(node_id) > 5
    assert p2p_id == node_id
    for literal in ("aitbc", "aitbc-follower"):
        assert node_id != literal


def test_two_runs_get_distinct_node_ids(tmp_path):
    r1, etc1 = _configure(tmp_path / "a")
    etc2 = tmp_path / "b-etc"
    script = f"""
        source {DEPLOY_SH}
        REPO_ROOT={REPO}
        AITBC_ETC_DIR={etc2}
        AITBC_SECRETS_DIR={tmp_path}/b-secrets
        configure_environment
    """
    r2 = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r1.returncode == 0 and r2.returncode == 0, r1.stderr + r2.stderr
    id1 = _env_val(etc1 / "node.env", "NODE_ID")
    id2 = _env_val(etc2 / "node.env", "NODE_ID")
    assert id1 != id2


def test_proposer_id_is_real_not_the_literal_placeholder(tmp_path):
    result, etc = _configure(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    proposer = _env_val(etc / "blockchain.env", "PROPOSER_ID")
    assert re.fullmatch(r"0x[0-9a-f]{40}", proposer), f"PROPOSER_ID={proposer!r}"
    assert "ait1<unique-proposer-id>" not in (etc / "blockchain.env").read_text()


def test_validate_env_gate_fails_deploy_on_bad_env(tmp_path):
    """A pre-existing blockchain.env keeping the PROPOSER_ID placeholder
    must fail the deploy — deploy.sh only substitutes placeholders in
    files it just created."""
    etc = tmp_path / "etc-aitbc"
    etc.mkdir(parents=True)
    (etc / "blockchain.env").write_text("CHAIN_ID=ait-testnet\nPROPOSER_ID=ait1<unique-proposer-id>\n")
    secrets = tmp_path / "run-secrets"
    script = f"""
        source {DEPLOY_SH}
        REPO_ROOT={REPO}
        AITBC_ETC_DIR={etc}
        AITBC_SECRETS_DIR={secrets}
        configure_environment
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode != 0
    assert "validation failed" in (result.stdout + result.stderr).lower()


def test_existing_real_node_id_is_preserved(tmp_path):
    etc = tmp_path / "etc-aitbc"
    etc.mkdir(parents=True)
    (etc / "node.env").write_text("NODE_ID=my-unique-node\nP2P_NODE_ID=p2p-1\n")
    secrets = tmp_path / "run-secrets"
    script = f"""
        source {DEPLOY_SH}
        REPO_ROOT={REPO}
        AITBC_ETC_DIR={etc}
        AITBC_SECRETS_DIR={secrets}
        configure_environment
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _env_val(etc / "node.env", "NODE_ID") == "my-unique-node"
    assert _env_val(etc / "node.env", "P2P_NODE_ID") == "p2p-1"
