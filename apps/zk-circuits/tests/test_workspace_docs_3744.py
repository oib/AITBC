"""Guard the documented ZK workspace and runtime artifact layout (#3744)."""

from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
RUNTIME_TREE = "apps/coordinator-api/src/coordinator_api/contexts/zk_applications/zk-circuits/"


def test_readme_documents_current_receipt_circuits_and_build_workflow() -> None:
    readme = (WORKSPACE / "README.md").read_text(encoding="utf-8")
    layout = readme.split("## Where the artifacts live", 1)[1].split("\n### ", 1)[0]
    assert f"`{RUNTIME_TREE}` | Default runtime tree." in layout
    for circuit in ("receipt_public", "receipt_model"):
        assert f"`{circuit}`" in layout
        assert (WORKSPACE / f"{circuit}.circom").is_file()
    assert "bash scripts/zk/build-circuits.sh --install" in readme
    for obsolete in ("contribute-zkey", "prepare-phase2", "circuit_0000/0001.zkey", "0.5.46"):
        assert obsolete not in readme


def test_workspace_ignore_explains_runtime_location_without_hiding_keys() -> None:
    ignore = (WORKSPACE / ".gitignore").read_text(encoding="utf-8")
    assert "receipt_simple_0001.zkey" not in ignore
    assert "package tree by default" in ignore
    patterns = {line.strip() for line in ignore.splitlines() if line.strip() and not line.startswith("#")}
    assert patterns == {"*.ptau", "*.wtns"}
