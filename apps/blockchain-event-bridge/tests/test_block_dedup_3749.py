"""Pins for #3749: block gossip deliveries are deduped by (height, hash)
and only acted on after ``block_finality_depth`` confirming heights."""

import pytest
from blockchain_event_bridge.bridge import BlockchainEventBridge
from blockchain_event_bridge.config import Settings


class _RecordingCoordinator:
    def __init__(self) -> None:
        self.blocks: list[dict] = []

    async def handle_block(self, block_data, transactions):
        self.blocks.append(block_data)

    async def close(self) -> None:
        pass


def _bridge(**overrides) -> tuple[BlockchainEventBridge, _RecordingCoordinator]:
    settings = Settings(
        enable_agent_daemon_trigger=False,
        enable_market_trigger=False,
        enable_coordinator_api_trigger=True,
        subscribe_blocks=False,
        subscribe_transactions=False,
        subscribe_contracts=False,
        **overrides,
    )
    bridge = BlockchainEventBridge(settings)
    coordinator = _RecordingCoordinator()
    bridge.coordinator_handler = coordinator
    return bridge, coordinator


def _block(height: int, block_hash: str, txs: int = 1) -> dict:
    return {
        "height": height,
        "hash": block_hash,
        "transactions": [{"type": "AI_JOB", "tx_hash": f"0xtx{height}-{i}"} for i in range(txs)],
    }


@pytest.mark.asyncio
async def test_duplicate_delivery_acts_once():
    """Same (height, hash) gossiped twice (PBFT retry/re-seal) acts once."""
    bridge, coordinator = _bridge(block_finality_depth=0)
    block = _block(100, "0xaaa")
    await bridge.handle_block_event(block)
    await bridge.handle_block_event(block)
    await bridge.handle_block_event(dict(block))
    assert len(coordinator.blocks) == 1


@pytest.mark.asyncio
async def test_conflicting_hash_at_processed_height_is_flagged(caplog):
    """A different hash at an already-acted height logs a conflict, no re-act."""
    bridge, coordinator = _bridge(block_finality_depth=0)
    await bridge.handle_block_event(_block(100, "0xaaa"))
    with caplog.at_level("WARNING"):
        await bridge.handle_block_event(_block(100, "0xbbb"))
    assert len(coordinator.blocks) == 1
    assert any("conflict" in r.message.lower() and "100" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_pending_height_keeps_newest_delivery():
    """A re-seal before finality replaces the pending block; only the
    newest hash is acted on."""
    bridge, coordinator = _bridge(block_finality_depth=2)
    await bridge.handle_block_event(_block(1, "0xold"))
    await bridge.handle_block_event(_block(1, "0xnew"))
    await bridge.handle_block_event(_block(2, "0xh2"))
    await bridge.handle_block_event(_block(3, "0xh3"))  # confirms height 1
    assert len(coordinator.blocks) == 1
    assert coordinator.blocks[0]["hash"] == "0xnew"


@pytest.mark.asyncio
async def test_finality_gate_delays_actions():
    """With depth=2 a block acts only after two higher heights are seen,
    and out-of-order delivery still confirms it."""
    bridge, coordinator = _bridge(block_finality_depth=2)
    await bridge.handle_block_event(_block(5, "0xh5"))
    assert coordinator.blocks == []
    await bridge.handle_block_event(_block(7, "0xh7"))
    # head=7 -> confirmed_below=5: height 5 acts, 7 stays pending.
    assert [b["height"] for b in coordinator.blocks] == [5]
    # Height 6 arrives late; head=8 -> confirmed_below=6: 6 acts, 7 waits.
    await bridge.handle_block_event(_block(8, "0xh8"))
    await bridge.handle_block_event(_block(6, "0xh6"))
    assert [b["height"] for b in coordinator.blocks] == [5, 6]
    await bridge.handle_block_event(_block(9, "0xh9"))
    assert [b["height"] for b in coordinator.blocks] == [5, 6, 7]


@pytest.mark.asyncio
async def test_zero_finality_depth_acts_immediately():
    """BLOCK_FINALITY_DEPTH=0 restores act-on-delivery (dedup still applies)."""
    bridge, coordinator = _bridge(block_finality_depth=0)
    await bridge.handle_block_event(_block(1, "0xh1"))
    assert len(coordinator.blocks) == 1


@pytest.mark.asyncio
async def test_missing_height_bypasses_gate():
    """Payloads without a usable height keep the legacy immediate path."""
    bridge, coordinator = _bridge(block_finality_depth=12)
    await bridge.handle_block_event({"transactions": [{"type": "AI_JOB"}]})
    assert len(coordinator.blocks) == 1


@pytest.mark.asyncio
async def test_default_finality_depth_is_twelve():
    """Default matches the contract subscriber's 12-block window."""
    assert Settings().block_finality_depth == 12
