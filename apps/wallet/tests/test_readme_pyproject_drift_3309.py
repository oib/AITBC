"""#3309 pins: README/pyproject drift — docs must describe the live surface.

The old README sold a "multi-chain, multi-asset daemon" with "29 Python
files" while src/ holds 49 and every /chains route is commented out, and
pyproject declared zero runtime dependencies.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]


def test_readme_drops_multi_chain_claims() -> None:
    text = (APP_DIR / "README.md").read_text()
    assert "Multi-chain wallet daemon" not in text
    assert "multiple blockchain networks" not in text
    assert "29 Python file" not in text


def test_readme_describes_live_surface() -> None:
    text = (APP_DIR / "README.md").read_text()
    for needle in ("/v1/rpc", "/v1/bridge", "/v1/exchange", "X-API-Key", "sell_admin"):
        assert needle in text, needle


def test_pyproject_declares_runtime_dependencies() -> None:
    data = tomllib.loads((APP_DIR / "pyproject.toml").read_text())
    deps = data["tool"]["poetry"]["dependencies"]
    for name in (
        "fastapi",
        "uvicorn",
        "httpx",
        "pydantic",
        "pydantic-settings",
        "argon2-cffi",
        "pynacl",
        "eth-account",
        "eth-utils",
        "eth-keys",
        "eth-typing",
        "click",
        "aitbc",
        "aitbc-shared",
        "aitbc-errors",
        "aitbc-sdk",
    ):
        assert name in deps, name


def test_unit_and_entrypoint_drop_multi_chain_wording() -> None:
    service = (APP_DIR / "aitbc-wallet.service").read_text()
    assert "Multi-Chain" not in service
    # #3303 deleted the __main__ entrypoint with the dead multi-chain
    # stack; if it ever returns it must not resurrect the wording.
    main_path = APP_DIR / "src/wallet_app/__main__.py"
    if main_path.exists():
        main = main_path.read_text()
        assert "Multi-Chain" not in main
        assert "multi-chain support" not in main
