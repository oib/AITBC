"""#5131 pins: bootstrap.env must carry the chain's rung heights.

AUDIT-BN-V35-PIN-NODE-ONLY-1, join strand: a follower bootstraps by copying
the hub-published bootstrap.env verbatim into ``/etc/aitbc/blockchain.env``
(the canonical home). Rungs absent from that file never reach the follower —
it validates with gates inactive that the hub enforces, the divergent-resolution
class again, this time by construction. Rung heights are consensus facts
visible to every peer — not key material — so the renderer must propagate
every STATE_TRANSITION_V*_HEIGHT assignment from the live env.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "genesis" / "render-bootstrap-env.sh"
TEMPLATE = REPO_ROOT / "examples" / "blockchain.env.open-island"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or not TEMPLATE.exists(), reason="needs bash + template")


@pytest.fixture
def harness(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "install"
    stub.write_text('#!/bin/bash\ncp "${@: -2:1}" "${@: -1}"\n')
    stub.chmod(0o755)
    src_env = tmp_path / "blockchain.env"
    out = tmp_path / "bootstrap.env"
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "TEMPLATE": str(TEMPLATE),
        "SOURCE_ENV": str(src_env),
        "OUT": str(out),
    }
    return {"src_env": src_env, "out": out, "env": env}


def run_render(harness: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT)], env=harness["env"], capture_output=True, text=True, timeout=30)


def base_source() -> str:
    return "CHAIN_ID=bc-2\nISLAND_ID=bc-2-island\nSUPPORTED_CHAINS=bc-2\nFOLLOWER_API_KEY=deadbeef\n"


class TestRungPropagation:
    def test_rung_heights_reach_the_bootstrap(self, harness):
        """Defect pin: the joining follower must inherit every rung pin."""
        harness["src_env"].write_text(base_source() + "STATE_TRANSITION_V33_HEIGHT=46110\nSTATE_TRANSITION_V35_HEIGHT=69000\n")
        result = run_render(harness)
        assert result.returncode == 0, result.stderr
        out = harness["out"].read_text()
        assert "STATE_TRANSITION_V33_HEIGHT=46110" in out
        assert "STATE_TRANSITION_V35_HEIGHT=69000" in out

    def test_all_rungs_propagate_not_a_fixed_subset(self, harness):
        """The key set proliferates as the chain evolves — a fixed allowlist
        would go stale at the next rung. Whatever the live env pins propagates."""
        harness["src_env"].write_text(base_source() + "STATE_TRANSITION_V42_HEIGHT=99999\n")
        result = run_render(harness)
        assert result.returncode == 0, result.stderr
        assert "STATE_TRANSITION_V42_HEIGHT=99999" in harness["out"].read_text()

    def test_inline_comment_suffix_is_not_propagated(self, harness):
        """systemd env files carry no inline comments (the repo rule), but a
        stray one must not corrupt the published value."""
        harness["src_env"].write_text(base_source() + "STATE_TRANSITION_V35_HEIGHT=69000 # activate\n")
        result = run_render(harness)
        assert result.returncode == 0, result.stderr
        out = harness["out"].read_text()
        assert "STATE_TRANSITION_V35_HEIGHT=69000\n" in out or out.rstrip().endswith("STATE_TRANSITION_V35_HEIGHT=69000")

    def test_non_integer_rung_value_fails_the_render(self, harness):
        """A corrupt rung line must never reach the consensus-critical public
        file — the render refuses rather than publish garbage."""
        harness["src_env"].write_text(base_source() + "STATE_TRANSITION_V35_HEIGHT=abc\n")
        result = run_render(harness)
        assert result.returncode != 0


class TestRungControls:
    def test_no_rungs_no_scatter(self, harness):
        """Control: a chain with no env-gated rungs renders cleanly."""
        harness["src_env"].write_text(base_source())
        result = run_render(harness)
        assert result.returncode == 0, result.stderr
        out = harness["out"].read_text()
        assert "STATE_TRANSITION" not in out
        assert "\n=\n" not in out and not any(line == "=" for line in out.splitlines()), (
            "empty rung set must emit no stray assignment line"
        )

    def test_key_material_still_never_published(self, harness):
        """Control: widening the copy set must not open the key-material door —
        the safety gate still refuses."""
        harness["src_env"].write_text(base_source() + "PROPOSER_KEY=0xsecret\nSTATE_TRANSITION_V35_HEIGHT=69000\n")
        result = run_render(harness)
        assert result.returncode != 0 or "PROPOSER_KEY" not in harness["out"].read_text()
