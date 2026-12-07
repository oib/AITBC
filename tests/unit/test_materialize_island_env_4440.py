"""#4440 pins: island env materialization helper.

``scripts/utils/materialize-island-chain-env.py`` computes which
ChainSettings keys an island chain currently inherits from the main
``blockchain.env`` so the operator can write them into
``blockchain-island.env`` before pinning ``AITBC_CHAIN_ENV_FILE``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "utils" / "materialize-island-chain-env.py"


def _run(tmp_path: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def _env(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text)
    return str(path)


def test_dry_run_lists_only_inherited_chain_settings_keys(tmp_path):
    main = _env(
        tmp_path,
        "blockchain.env",
        "CHAIN_ID=bc-2\nBLOCK_TIME_SECONDS=5\nGOSSIP_AUTH_SIGN_CHAIN_SCOPE=true\nNOT_A_SETTING_KEY=zzz\n",
    )
    island = _env(tmp_path, "blockchain-island.env", "CHAIN_ID=bc-2-island-1\n")
    node = _env(tmp_path, "node-island.env", "GOSSIP_AUTH_SIGN_CHAIN_SCOPE=false\n")
    out = _env(tmp_path, "out.env", "")
    proc = _run(
        tmp_path,
        "--main-env",
        main,
        "--island-env",
        island,
        "--island-env",
        node,
        "--out",
        out,
        "--field-names",
        "CHAIN_ID,BLOCK_TIME_SECONDS,GOSSIP_AUTH_SIGN_CHAIN_SCOPE",
    )
    assert proc.returncode == 0, proc.stderr
    # CHAIN_ID covered by island file, GOSSIP_* covered by node-island —
    # only BLOCK_TIME_SECONDS is inherited.
    assert "BLOCK_TIME_SECONDS=5" in proc.stdout
    assert "CHAIN_ID=bc-2" not in proc.stdout
    assert "GOSSIP_AUTH_SIGN_CHAIN_SCOPE" not in proc.stdout
    assert "NOT_A_SETTING_KEY" not in proc.stdout
    assert "--apply" in proc.stdout or "apply" in proc.stdout


def test_apply_appends_missing_keys(tmp_path):
    main = _env(tmp_path, "blockchain.env", "BLOCK_TIME_SECONDS=5\n")
    island = _env(tmp_path, "blockchain-island.env", "")
    out = _env(tmp_path, "out.env", "EXISTING=1\n")
    proc = _run(
        tmp_path,
        "--main-env",
        main,
        "--island-env",
        island,
        "--out",
        out,
        "--field-names",
        "BLOCK_TIME_SECONDS",
        "--apply",
    )
    assert proc.returncode == 0, proc.stderr
    text = Path(out).read_text()
    assert "EXISTING=1" in text
    assert "BLOCK_TIME_SECONDS=5" in text


def test_apply_is_idempotent(tmp_path):
    main = _env(tmp_path, "blockchain.env", "BLOCK_TIME_SECONDS=5\n")
    out = _env(tmp_path, "out.env", "")
    args = [
        "--main-env",
        main,
        "--island-env",
        "/nonexistent",
        "--out",
        out,
        "--field-names",
        "BLOCK_TIME_SECONDS",
        "--apply",
    ]
    assert _run(tmp_path, *args).returncode == 0
    second = _run(tmp_path, *args)
    assert second.returncode == 0
    assert "no inherited" in second.stdout
    assert Path(out).read_text().count("BLOCK_TIME_SECONDS=5") == 1


def test_out_file_counts_as_coverage(tmp_path):
    main = _env(tmp_path, "blockchain.env", "BLOCK_TIME_SECONDS=5\n")
    island = _env(tmp_path, "blockchain-island.env", "")
    out = _env(tmp_path, "out.env", "BLOCK_TIME_SECONDS=7\n")
    proc = _run(
        tmp_path,
        "--main-env",
        main,
        "--island-env",
        island,
        "--out",
        out,
        "--field-names",
        "BLOCK_TIME_SECONDS",
    )
    assert "no inherited" in proc.stdout
