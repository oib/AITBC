"""#4047: the ollama-gate unit must not load the node-wide env files.

``EnvironmentFile`` cannot filter keys, so ``blockchain.env`` + ``node.env``
handed this proxy ~130 variables it does not need (incl. FOLLOWER_API_KEY).
The unit now loads only the dedicated ``/etc/aitbc/ollama-gate.env`` —
required, like ``aitbc-wallet.env`` (#3306) — whose example ships in the
app dir.
"""

from __future__ import annotations

from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
UNIT = APP_DIR / "aitbc-ollama-gate.service"
ENV_EXAMPLE = APP_DIR / "ollama-gate.env.example"


def _env_files() -> list[str]:
    return [line.split("=", 1)[1].strip() for line in UNIT.read_text().splitlines() if line.startswith("EnvironmentFile")]


def test_unit_loads_only_the_dedicated_env_file() -> None:
    env_files = _env_files()
    assert env_files == ["/etc/aitbc/ollama-gate.env"]


def test_dedicated_env_file_is_required() -> None:
    # No '-' prefix: a missing file must fail the unit, not silently degrade
    # paid-job verification (same choice as aitbc-wallet.env, #3306).
    for line in UNIT.read_text().splitlines():
        if line.startswith("EnvironmentFile") and "ollama-gate.env" in line:
            assert line == "EnvironmentFile=/etc/aitbc/ollama-gate.env"
            return
    raise AssertionError("ollama-gate.env not referenced by the unit")


def test_env_example_covers_the_values_the_gate_reads() -> None:
    text = ENV_EXAMPLE.read_text()
    for var in (
        "MARKET_VERIFY_URL",
        "CHAIN_ID",
        "AITBC_WALLET_DIR",
        "OLLAMA_GATE_ALLOWED_MODELS",
        "OLLAMA_BACKEND_URL",
    ):
        assert var in text
