"""Pins for #3899 residuals in blockchain-event-bridge.

- ``_pending_blocks`` entries are slim records (height/hash/tx_count), not
  full gossip payloads — the buffer is count-bounded, so payload bytes
  must be bounded by construction.
- Heights evicted from the pending buffer are recorded in
  ``_processed_heights`` so a gossip re-delivery cannot re-enter and churn.
- ``_connect_gossip`` shuts down a stale broker before replacing it —
  a failed resubscribe otherwise leaked broker+client per retry cycle.
- ``websockets`` is not imported at module load (subscriber disabled by
  default); it resolves lazily on first handled exception.
"""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import blockchain_event_bridge.bridge as bridge_module
from blockchain_event_bridge.bridge import BlockchainEventBridge
from blockchain_event_bridge.config import Settings
from blockchain_event_bridge.event_subscribers.blocks import BlockEventSubscriber
from blockchain_event_bridge.event_subscribers.transactions import TransactionEventSubscriber

_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_SRC = Path(__file__).resolve().parents[1] / "src"
_TS_MODULE = "blockchain_event_bridge.event_subscribers.transactions"


def _bridge(**overrides) -> BlockchainEventBridge:
    return BlockchainEventBridge(Settings(subscribe_blocks=False, subscribe_transactions=False, **overrides))


def _block(height: int, block_hash: str, txs: int = 1) -> dict:
    return {
        "height": height,
        "hash": block_hash,
        "transactions": [{"type": "AI_JOB", "tx_hash": f"0xtx{height}-{i}"} for i in range(txs)],
    }


@pytest.mark.asyncio
async def test_pending_blocks_store_slim_records() -> None:
    """Buffered entries carry only height/hash/tx_count — never the payload."""
    bridge = _bridge(block_finality_depth=12)
    await bridge.handle_block_event(_block(1, "0xaaa", txs=7))
    record = bridge._pending_blocks[1]
    assert set(record) == {"height", "hash", "tx_count"}
    assert record == {"height": 1, "hash": "0xaaa", "tx_count": 7}


@pytest.mark.asyncio
async def test_evicted_pending_heights_recorded_processed(monkeypatch) -> None:
    """Buffer-full eviction marks heights seen; redelivery is deduped."""
    monkeypatch.setattr(bridge_module, "_MAX_PENDING_BLOCKS", 3)
    bridge = _bridge(block_finality_depth=12)
    acted: list[dict] = []

    async def _record(block_data):
        acted.append(block_data)

    bridge._act_on_block = _record  # type: ignore[method-assign]

    for height in range(1, 6):
        await bridge.handle_block_event(_block(height, f"0xh{height}"))

    # Cap 3: heights 1 and 2 were evicted as heights 4 and 5 arrived.
    assert set(bridge._pending_blocks) == {3, 4, 5}
    assert 1 in bridge._processed_heights
    assert 2 in bridge._processed_heights
    assert bridge._processed_heights[1] == "0xh1"

    # A gossip re-delivery of an evicted height is deduped, not re-buffered.
    await bridge.handle_block_event(_block(1, "0xh1"))
    assert 1 not in bridge._pending_blocks
    assert acted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("subscriber_cls", [BlockEventSubscriber, TransactionEventSubscriber])
async def test_connect_gossip_shuts_down_stale_broker(subscriber_cls, monkeypatch) -> None:
    """Replacing a live broker on reconnect must not leak it."""
    stale_broker = AsyncMock()
    created: list[object] = []
    # signature parity with GossipBroker

    def _factory(backend):  # noqa: ARG001
        broker = AsyncMock()
        broker.subscribe = AsyncMock(return_value=object())
        created.append(broker)
        return broker

    # aitbc_chain is not importable in this app's pytest context — inject a
    # fake gossip module the same way test_subscriber_health_3750 does.
    fake_gossip = types.ModuleType("aitbc_chain.gossip")
    fake_gossip.create_backend = lambda *a, **k: object()
    fake_gossip.GossipBroker = _factory
    fake_pkg = types.ModuleType("aitbc_chain")
    fake_pkg.gossip = fake_gossip
    sys.modules["aitbc_chain"] = fake_pkg
    sys.modules["aitbc_chain.gossip"] = fake_gossip
    try:
        subscriber = subscriber_cls(Settings(subscribe_blocks=False, subscribe_transactions=False))
        subscriber._broker = stale_broker
        subscriber._subscription = None

        await subscriber._connect_gossip()
    finally:
        sys.modules.pop("aitbc_chain", None)
        sys.modules.pop("aitbc_chain.gossip", None)

    stale_broker.shutdown.assert_awaited_once()
    assert subscriber._broker is created[0]
    assert subscriber._broker is not stale_broker


def test_transactions_module_does_not_import_websockets() -> None:
    """websockets resolves lazily — absent at import, present on demand."""
    code = (
        "import sys\n"
        f"import {_TS_MODULE}\n"
        "assert 'websockets' not in sys.modules, 'websockets imported eagerly'\n"
        f"{_TS_MODULE}._ops_errors()\n"
        "assert 'websockets' in sys.modules, 'lazy resolution failed'\n"
    )
    env = os.environ.copy()
    pythonpath = [str(_REPO_ROOT), str(_APP_SRC), str(_REPO_ROOT / "packages" / "aitbc-shared")]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    subprocess.run([sys.executable, "-c", code], env=env, check=True)
