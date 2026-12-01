"""#3713 pins — explorer unit sandboxing and env scoping.

The explorer is the most exposed Python service (public HTTP on hub) yet ran
as the ``aitbc`` uid that owns ``/var/lib/aitbc/keystore`` and ``wallets``,
with ``ProtectSystem=full``, write access to all of ``/var/lib/aitbc`` and
``/opt/aitbc``, and ``blockchain.env`` + ``node.env`` in its environment —
including ``FOLLOWER_API_KEY``, which it never uses. Pins assert the
hardened unit file.
"""

from __future__ import annotations

import re
from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "aitbc-blockchain-explorer.service"


def _service_section() -> str:
    text = UNIT.read_text()
    m = re.search(r"\[Service\](.*?)(?=\n\[|\Z)", text, re.S)
    assert m, "unit file has no [Service] section"
    return m.group(1)


def _directives() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in _service_section().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out.setdefault(key.strip(), []).append(val.strip())
    return out


def test_env_file_is_explorer_only():
    """blockchain.env/node.env must go: they carry FOLLOWER_API_KEY and every
    other service secret into a process that never reads them."""
    env_files = _directives().get("EnvironmentFile", [])
    assert env_files == ["-/etc/aitbc/%N.env"]
    for banned in ("blockchain.env", "node.env", "blockchain-secrets.env"):
        assert banned not in " ".join(env_files)


def test_protect_system_is_strict():
    assert _directives().get("ProtectSystem") == ["strict"]


def test_readwrite_paths_are_minimal():
    values = _directives().get("ReadWritePaths", [])
    assert len(values) == 1
    paths = set(values[0].split())
    # chain.db data dir (sqlite WAL -shm fallback), the service's own log
    # subtree parent, and the RuntimeDirectory — nothing else.
    assert paths == {"/var/lib/aitbc/data", "/var/log/aitbc", "/run/aitbc"}
    # The old blanket grants must be gone.
    assert "/var/lib/aitbc" not in paths
    assert "/opt/aitbc" not in paths


def test_secret_stores_and_shared_env_files_are_inaccessible():
    values = _directives().get("InaccessiblePaths", [])
    paths = {path for value in values for path in value.split()}
    assert paths == {
        "-/var/lib/aitbc/keystore",
        "-/var/lib/aitbc/wallets",
        "-/var/lib/aitbc/wallets-retired",
        "-/var/lib/aitbc/agent_keys",
        "-/var/lib/aitbc/island_credentials.json",
        "-/var/lib/aitbc/ops-signer",
        "-/var/lib/aitbc/ops-signer-ledger",
        "-/etc/aitbc/blockchain.env",
        "-/etc/aitbc/node.env",
        "-/etc/aitbc/blockchain-secrets.env",
    }


def test_protect_home_fully_hides_home():
    assert _directives().get("ProtectHome") == ["yes"]
