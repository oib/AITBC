"""#4512 / INC-NODE2-SHOP-GHOST-UNITS-9DEC-1: link-systemd must refuse to
sweep on a corrupted role.

node2's legacy node.env carried inline comments on the role lines
(`MARKET_ROLE=shop            # customer | shop | provider`). systemd-faithful
parsing keeps the comment inside the value, the shop axis silently mismatched
every branch in get_allowed_services, and the reconcile sweep deleted the six
shop/gpu unit symlinks as "modeled but excluded" — while the processes kept
running as ghosts with no unit definition left. The role axes now hard-stop
the script on any value carrying whitespace or '#'.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/utils/link-systemd.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _write_envs(tmp_path: Path, node_env: str) -> tuple[Path, Path]:
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "node.env").write_text(node_env)
    (etc / "blockchain.env").write_text("BLOCKCHAIN_MODE=follower\n")
    return etc / "blockchain.env", etc / "node.env"


def _run_get_node_role(tmp_path: Path, node_env: str) -> subprocess.CompletedProcess[str]:
    """Drive exactly the script's get_node_role() against scratch env files —
    extracted by function boundary so the pin tests the shipped logic, not a
    copy of it."""
    blockchain_env, node_env_file = _write_envs(tmp_path, node_env)
    harness = f"""
set -u
SYSTEMD_ENV={str(REPO_ROOT / "scripts/utils/systemd-env.sh")!r}
BLOCKCHAIN_ENV_FILE={str(blockchain_env)!r}
NODE_ENV_FILE={str(node_env_file)!r}
eval "$(sed -n '/^get_node_role() {{/,/^}}/p' {str(SCRIPT)!r})"
get_node_role
"""
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)


def test_corrupted_role_axis_hard_stops(tmp_path: Path) -> None:
    result = _run_get_node_role(tmp_path, "MARKET_ROLE=shop            # customer | shop | provider\nHARDWARE_PROFILE=gpu\n")
    assert result.returncode != 0
    assert result.stdout.strip() == "", f"no role may be emitted for corrupted input: {result.stdout!r}"
    assert "corrupted role" in result.stderr


def test_clean_role_resolves_shop_gpu(tmp_path: Path) -> None:
    result = _run_get_node_role(tmp_path, "MARKET_ROLE=shop\nHARDWARE_PROFILE=gpu\n")
    assert result.returncode == 0
    assert result.stdout.strip() == "follower:shop:gpu"


def test_comment_on_own_line_does_not_corrupt(tmp_path: Path) -> None:
    result = _run_get_node_role(
        tmp_path, "# customer | shop | provider\nMARKET_ROLE=shop\n# nogpu | gpu\nHARDWARE_PROFILE=gpu\n"
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "follower:shop:gpu"


def test_script_exits_before_any_sweep_when_role_resolution_fails() -> None:
    """The caller contract: get_node_role failure must stop the script before
    the reconcile sweep — the deletion only happened because the corruption
    passed through silently."""
    src = SCRIPT.read_text()
    assert "NODE_ROLE=$(get_node_role) || " in src and "exit 1" in src.split("NODE_ROLE=$(get_node_role)")[1][:200]
