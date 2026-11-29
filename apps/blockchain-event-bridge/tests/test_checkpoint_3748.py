"""Pins for #3748: persisted contract checkpoints survive a failed startup
/head, stop() never wipes unscanned contracts, and stop() closes the client."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from blockchain_event_bridge.config import Settings
from blockchain_event_bridge.event_subscribers import contracts as contracts_mod
from blockchain_event_bridge.event_subscribers.contracts import ContractEventSubscriber
from aitbc.exceptions import NetworkError


@pytest.fixture
def checkpoint_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "contract_checkpoints.json"
    monkeypatch.setattr(contracts_mod, "_CHECKPOINT_PATH", path)
    monkeypatch.setattr(contracts_mod, "_CHECKPOINT_DIR", tmp_path)
    return path


def _subscriber_with_market() -> ContractEventSubscriber:
    return ContractEventSubscriber(Settings(market_address="0xmarket"))


def test_checkpoints_load_in_init_without_head(checkpoint_path: Path) -> None:
    """Persisted heights are in memory before any RPC call (#3748)."""
    checkpoint_path.write_text(json.dumps({"AgentServiceMarket": 150}))
    subscriber = _subscriber_with_market()
    assert subscriber.last_processed_blocks["AgentServiceMarket"] == 150
    assert subscriber._client is None  # no RPC needed to load them


@pytest.mark.asyncio
async def test_failed_init_keeps_persisted_checkpoint(checkpoint_path: Path) -> None:
    """A /head failure at startup must not drop the persisted height, and
    the first poll resumes from it instead of seeding head-100."""
    checkpoint_path.write_text(json.dumps({"AgentServiceMarket": 150}))
    subscriber = _subscriber_with_market()
    client = AsyncMock()
    client.get = AsyncMock(side_effect=NetworkError("rpc down"))
    subscriber._client = client

    await subscriber._initialize_block_tracking()
    assert subscriber.last_processed_blocks["AgentServiceMarket"] == 150

    # First poll at head 1000 must resume at 150, not seed 900.
    assert subscriber._checkpoint_for("AgentServiceMarket", 1000) == 150


@pytest.mark.asyncio
async def test_stop_after_failed_init_preserves_file(checkpoint_path: Path) -> None:
    """stop() used to dump the empty in-memory dict over the checkpoint file."""
    checkpoint_path.write_text(json.dumps({"AgentServiceMarket": 150, "OtherContract": 77}))
    subscriber = _subscriber_with_market()
    client = AsyncMock()
    client.get = AsyncMock(side_effect=NetworkError("rpc down"))
    subscriber._client = client
    await subscriber._initialize_block_tracking()
    await subscriber.stop()

    saved = json.loads(checkpoint_path.read_text())
    assert saved["AgentServiceMarket"] == 150
    # Contract not configured this run keeps its persisted checkpoint too.
    assert saved["OtherContract"] == 77


@pytest.mark.asyncio
async def test_stop_closes_http_client(checkpoint_path: Path) -> None:
    subscriber = _subscriber_with_market()
    client = AsyncMock()
    subscriber._client = client
    await subscriber.stop()
    client.close.assert_awaited_once()
    assert subscriber._client is None
