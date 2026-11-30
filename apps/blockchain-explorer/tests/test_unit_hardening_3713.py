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


def _directives() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in _service_section().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip()
    return out


def test_env_file_is_explorer_only():
    """blockchain.env/node.env must go: they carry FOLLOWER_API_KEY and every
    other service secret into a process that never reads them."""
    d = _directives()
    env_files = [v for k, v in d.items() if k == "EnvironmentFile"]
    assert env_files == ["-/etc/aitbc/%N.env"]
    for banned in ("blockchain.env", "node.env", "blockchain-secrets.env"):
        assert banned not in " ".join(env_files)


def test_protect_system_is_strict():
    assert _directives().get("ProtectSystem") == "strict"


def test_readwrite_paths_are_minimal():
    paths = set(_directives().get("ReadWritePaths", "").split())
    # chain.db data dir (sqlite WAL -shm fallback), the service's own log
    # subtree parent, and the RuntimeDirectory — nothing else.
    assert paths == {"/var/lib/aitbc/data", "/var/log/aitbc", "/run/aitbc"}
    # The old blanket grants must be gone.
    assert "/var/lib/aitbc" not in paths
    assert "/opt/aitbc" not in paths


def test_secret_stores_are_inaccessible():
    blocked = set(_directives().get("InaccessiblePaths", "").split())
    for required in (
        "/var/lib/aitbc/keystore",
        "/var/lib/aitbc/wallets",
        "/var/lib/aitbc/agent_keys",
        "/var/lib/aitbc/island_credentials.json",
    ):
        assert required in blocked


def test_protect_home_fully_hides_home():
    assert _directives().get("ProtectHome") == "yes"
