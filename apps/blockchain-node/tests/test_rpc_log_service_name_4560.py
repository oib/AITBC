"""#4560: main and island RPC processes must not share one file log."""

from __future__ import annotations

from pathlib import Path

import pytest

from aitbc.aitbc_logging import _get_log_file_path
from aitbc_chain.app import (
    _RPC_LOG_SERVICE_NAME_DEFAULT,
    _RPC_LOG_SERVICE_NAME_ENV,
    _rpc_log_service_name,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ISLAND_UNIT = REPO_ROOT / "apps/blockchain-node/aitbc-blockchain-rpc-island.service"


def test_rpc_log_service_name_defaults_to_main_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_RPC_LOG_SERVICE_NAME_ENV, raising=False)
    assert _rpc_log_service_name() == _RPC_LOG_SERVICE_NAME_DEFAULT == "blockchain-rpc"


def test_rpc_log_service_name_accepts_island_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_RPC_LOG_SERVICE_NAME_ENV, "blockchain-rpc-island")
    assert _rpc_log_service_name() == "blockchain-rpc-island"


def test_rpc_log_service_name_rejects_unsafe_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_RPC_LOG_SERVICE_NAME_ENV, "../outside")
    with pytest.warns(RuntimeWarning, match="invalid AITBC_RPC_LOG_SERVICE_NAME"):
        assert _rpc_log_service_name() == "blockchain-rpc"


def test_island_override_resolves_distinct_log_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv(_RPC_LOG_SERVICE_NAME_ENV, "blockchain-rpc-island")

    log_path = _get_log_file_path(_rpc_log_service_name())

    assert log_path == tmp_path / "blockchain-rpc-island" / "blockchain-rpc-island.log"
    assert log_path != tmp_path / "blockchain-rpc" / "blockchain-rpc.log"


def test_island_unit_assigns_distinct_log_service_name() -> None:
    unit = ISLAND_UNIT.read_text(encoding="utf-8")
    assert "Environment=AITBC_RPC_LOG_SERVICE_NAME=blockchain-rpc-island" in unit
