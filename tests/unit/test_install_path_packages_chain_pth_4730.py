"""#4730 NODE-HUB-REGISTER-IMPORT-1 — install-path-packages.sh must expose
apps/blockchain-node/src to every venv it prepares.

`aitbc node hub register|unregister` lazily import aitbc_chain.network.* —
a service tree pip never installs. The fix is a path .pth (same mechanism
as aitbc-agent-core) plus a non-fatal import probe: minimal extra venvs may
legitimately lack the third-party deps and never run `node hub`.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/utils/install-path-packages.sh"


def test_script_exposes_blockchain_node_src_via_pth() -> None:
    text = SCRIPT.read_text()
    assert "aitbc-chain-node-src.pth" in text
    assert "sysconfig.get_paths()['purelib']" in text
    assert '"$REPO_ROOT/apps/blockchain-node/src"' in text


def test_script_probes_hub_imports_without_failing() -> None:
    text = SCRIPT.read_text()
    assert "import aitbc_chain.network.hub_manager, aitbc_chain.network.hub_discovery" in text
    # The probe warns; it must not return 1 — extra venvs may lack deps.
    probe = text[text.index("aitbc_chain.network.hub_manager") :]
    tail = probe.split('echo "[OK] Path packages installed')[0]
    assert "WARN" in tail
    assert "return 1" not in tail


def test_hub_py_names_missing_package() -> None:
    text = (REPO_ROOT / "cli/aitbc_cli/commands/node/hub.py").read_text()
    assert "_import_hub_backend" in text
    assert "blockchain-node package (aitbc_chain)" in text
    assert "PYTHONPATH=<repo>/apps/blockchain-node/src" in text
