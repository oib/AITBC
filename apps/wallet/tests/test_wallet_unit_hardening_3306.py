"""#3306 pins: aitbc-wallet.service env overshare, UMask, writable checkout."""

from __future__ import annotations

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
UNIT = (APP_DIR / "aitbc-wallet.service").read_text()


def _service_directives() -> list[str]:
    """Non-comment, non-empty lines inside the [Service] section."""
    lines = []
    in_service = False
    for raw in UNIT.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_service = line == "[Service]"
            continue
        if in_service and line and not line.startswith("#"):
            lines.append(line)
    return lines


def test_umask_is_owner_only() -> None:
    assert "UMask=0077" in _service_directives()


def test_shared_env_files_not_loaded() -> None:
    for shared in ("blockchain.env", "blockchain-secrets.env", "node.env", "exchange.env"):
        assert not any(shared in d for d in _service_directives()), shared


def test_dedicated_env_file_is_required() -> None:
    env_lines = [d for d in _service_directives() if d.startswith("EnvironmentFile=")]
    assert env_lines == ["EnvironmentFile=/etc/aitbc/aitbc-wallet.env"]


def test_checkout_not_writable() -> None:
    rw = next(d for d in _service_directives() if d.startswith("ReadWritePaths="))
    paths = rw.split("=", 1)[1].split()
    assert "/opt/aitbc" not in paths
    assert "/var/lib/aitbc" in paths


def test_env_example_covers_secret_surface() -> None:
    example = (APP_DIR / "aitbc-wallet.env.example").read_text()
    for var in (
        "WALLET_API_KEY",
        "WALLET_IMPORT_PASSWORD",
        "COORDINATOR_API_KEY",
        "ETH_WALLET_PRIVATE_KEY",
        "GENESIS_WALLET_PRIVATE_KEY",
        "EXCHANGE_API_KEY",
    ):
        assert re.search(rf"^{var}=", example, re.MULTILINE), var
