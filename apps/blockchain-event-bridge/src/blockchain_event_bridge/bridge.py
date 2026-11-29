"""Core bridge logic for blockchain event to agent trigger mapping."""

import asyncio
import inspect
import time
from collections import OrderedDict
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

from .action_handlers.agent_daemon import AgentDaemonHandler
from .action_handlers.coordinator_api import CoordinatorAPIHandler
from .action_handlers.market import MarketHandler
from .config import Settings
from .event_subscribers.blocks import BlockEventSubscriber
from .event_subscribers.contracts import ContractEventSubscriber
from .event_subscribers.transactions import TransactionEventSubscriber
from .metrics import (
    action_execution_duration_seconds,
    actions_failed_total,
    actions_triggered_total,
    event_processing_duration_seconds,
    events_processed_total,
    events_received_total,
)

logger = get_logger(__name__)

# Bounds for the block dedup/finality state (#3749): gossip re-delivers a
# height on PBFT re-seal and retry rounds, so processed heights are kept
# long enough to catch late duplicates without growing forever.
_MAX_PENDING_BLOCKS = 512
_MAX_PROCESSED_HEIGHTS = 4096


class BlockchainEventBridge:
    """Main bridge service connecting blockchain events to agent actions."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._running = False
        self._tasks: set[asyncio.Task[Any]] = set()
        # subscriber name -> run task, for /health liveness (#3750)
        self._subscriber_tasks: dict[str, asyncio.Task[Any]] = {}
        # monotonic timestamp of the last delivered block event (#3750)
        self._last_block_event_at: float | None = None
        self._started_at: float | None = None
        # height -> block payload awaiting finality confirmation
        self._pending_blocks: dict[int, dict[str, Any]] = {}
        # height -> block hash of blocks already acted on (bounded LRU)
        self._processed_heights: OrderedDict[int, str | None] = OrderedDict()
        self._head_height = -1
        self.block_subscriber: BlockEventSubscriber | None = None
        self.transaction_subscriber: TransactionEventSubscriber | None = None
        self.contract_subscriber: ContractEventSubscriber | None = None
        self.coordinator_handler: CoordinatorAPIHandler | None = None
        self.agent_daemon_handler: AgentDaemonHandler | None = None
        self.market_handler: MarketHandler | None = None

    async def start(self) -> None:
        """Start the bridge service."""
        if self._running:
            logger.warning("Bridge already running")
            return
        logger.info("Initializing blockchain event bridge...")
        if self.settings.enable_coordinator_api_trigger:
            self.coordinator_handler = CoordinatorAPIHandler(
                self.settings.coordinator_api_url, self.settings.coordinator_api_key
            )
            logger.info("Coordinator API handler initialized")
        if self.settings.enable_agent_daemon_trigger:
            self.agent_daemon_handler = AgentDaemonHandler(self.settings.blockchain_rpc_url)
            logger.info("Agent daemon handler initialized")
        if self.settings.enable_market_trigger:
            self.market_handler = MarketHandler(self.settings.coordinator_api_url, self.settings.coordinator_api_key)
            logger.info("Market handler initialized")
        if self.settings.subscribe_blocks:
            self.block_subscriber = BlockEventSubscriber(self.settings)
            self.block_subscriber.set_bridge(self)
            task = create_task_with_logging(self.block_subscriber.run(), name="block-subscriber")
            self._tasks.add(task)
            self._subscriber_tasks["blocks"] = task
            logger.info("Block event subscriber started")
        if self.settings.subscribe_transactions:
            # CE-009: this topic is unauthenticated gossip — enabling it
            # re-exposes the forged-event confused-deputy path.
            logger.warning(
                "SUBSCRIBE_TRANSACTIONS enabled: transaction gossip events are unauthenticated "
                "(CE-009) and can trigger coordinator/agent actions with forged payloads"
            )
            self.transaction_subscriber = TransactionEventSubscriber(self.settings)
            self.transaction_subscriber.set_bridge(self)
            task = create_task_with_logging(self.transaction_subscriber.run(), name="transaction-subscriber")
            self._tasks.add(task)
            self._subscriber_tasks["transactions"] = task
            logger.info("Transaction event subscriber started")
        if self.settings.subscribe_contracts:
            self.contract_subscriber = ContractEventSubscriber(self.settings)
            self.contract_subscriber.set_bridge(self)
            task = create_task_with_logging(self.contract_subscriber.run(), name="contract-subscriber")
            self._tasks.add(task)
            self._subscriber_tasks["contracts"] = task
            logger.info("Contract event subscriber started")
        self._running = True
        self._started_at = time.monotonic()
        logger.info("Blockchain event bridge started successfully")

    async def stop(self) -> None:
        """Stop the bridge service."""
        if not self._running:
            return
        logger.info("Stopping blockchain event bridge...")
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._subscriber_tasks.clear()
        self._last_block_event_at = None
        self._started_at = None
        # BRIDGE-EVT-SUBSCRIBER-1 (#1431): cancelling the run tasks is not
        # enough — each subscriber's stop() releases its gossip
        # Subscription/broker (or the contract subscriber's HTTP client and
        # checkpoint flush) and clears its _running flag so a later start()
        # is not refused as "already running". Await the async stops, call
        # the sync contract one, and contain per-subscriber failures.
        for subscriber in (
            self.block_subscriber,
            self.transaction_subscriber,
            self.contract_subscriber,
        ):
            if subscriber is None:
                continue
            try:
                result = subscriber.stop()
                if inspect.isawaitable(result):
                    await result
            except Exception as e:
                logger.error("Error stopping %s subscriber: %s", type(subscriber).__name__, e, exc_info=True)
        # Close any handlers that opened persistent HTTP clients.
        for handler in (
            self.coordinator_handler,
            self.agent_daemon_handler,
            self.market_handler,
        ):
            if handler is not None:
                await handler.close()
        self._running = False
        logger.info("Blockchain event bridge stopped")

    @property
    def is_running(self) -> bool:
        """Check if the bridge is running."""
        return self._running

    def health_details(self) -> dict[str, Any]:
        """Liveness detail for /health (#3750).

        A dead subscriber task or a stale block-event stream must not
        report healthy: hub once hid a ~2h bridge outage behind
        ``bridge_running: true``. ``healthy`` is False when the bridge is
        not running, any enabled subscriber's task has ended, or — while
        the block subscriber is enabled — no block event has arrived within
        ``block_event_stale_seconds``.
        """
        now = time.monotonic()
        subscribers: dict[str, Any] = {}
        healthy = self._running
        for name, subscriber in (
            ("blocks", self.block_subscriber),
            ("transactions", self.transaction_subscriber),
            ("contracts", self.contract_subscriber),
        ):
            if subscriber is None:
                continue
            task = self._subscriber_tasks.get(name)
            alive = task is not None and not task.done()
            last_event_at = getattr(subscriber, "last_event_at", None)
            subscribers[name] = {
                "alive": alive,
                "last_event_age_seconds": round(now - last_event_at, 1) if last_event_at else None,
            }
            if not alive:
                healthy = False
        block_age = round(now - self._last_block_event_at, 1) if self._last_block_event_at else None
        if self.block_subscriber is not None:
            # Stale = no block event for longer than the threshold, measured
            # from start while no event has ever arrived (startup grace).
            stale_ref = self._last_block_event_at or self._started_at
            stale_age = now - stale_ref if stale_ref is not None else 0.0
            if stale_age > self.settings.block_event_stale_seconds:
                healthy = False
        return {
            "bridge_running": self._running,
            "healthy": healthy,
            "seconds_since_last_block_event": block_age,
            "subscribers": subscribers,
        }

    async def handle_block_event(self, block_data: dict[str, Any]) -> None:
        """Handle a new block event."""
        self._last_block_event_at = time.monotonic()
        event_type = "block"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                for ready_block in self._admit_block(block_data):
                    await self._act_on_block(ready_block)
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing block event: %s", e, exc_info=True)

    def _admit_block(self, block_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Dedup and buffer one gossip block delivery; return blocks to act on.

        The chain re-publishes a height on PBFT re-seal and retry rounds
        (#3749): an exact (height, hash) repeat is skipped, a different hash
        at an already-acted height is logged as a conflict, and a pending
        height keeps the newest delivery. A block only becomes actionable
        once ``block_finality_depth`` higher heights have been seen, so a
        re-sealed block never triggers actions for transactions that did
        not become final. Payloads without a usable height bypass the gate
        (legacy behavior).
        """
        try:
            height = int(block_data.get("height"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            logger.warning(
                "Block event without usable height; processing undeduplicated: %s",
                {k: block_data.get(k) for k in ("height", "hash")},
            )
            return [block_data]

        block_hash = block_data.get("hash")
        self._head_height = max(self._head_height, height)

        if self._already_acted(height, block_hash):
            return []
        if self._admit_pending(height, block_hash, block_data):
            return []
        return self._drain_confirmed()

    def _already_acted(self, height: int, block_hash: Any) -> bool:
        """True when this height was already acted on; logs dup/conflict."""
        if height not in self._processed_heights:
            return False
        seen_hash = self._processed_heights[height]
        if block_hash and seen_hash and block_hash != seen_hash:
            logger.warning(
                "Block hash conflict at processed height %s: acted on %s, delivery carried %s",
                height,
                seen_hash,
                block_hash,
            )
        else:
            logger.info("Skipping duplicate block delivery: height=%s hash=%s", height, block_hash)
        return True

    def _admit_pending(self, height: int, block_hash: Any, block_data: dict[str, Any]) -> bool:
        """Buffer a first-seen pending block; True when it was a dup/conflict."""
        pending = self._pending_blocks.get(height)
        if pending is not None:
            pending_hash = pending.get("hash")
            if block_hash and pending_hash and block_hash != pending_hash:
                logger.warning(
                    "Block hash conflict at pending height %s: %s replaced by %s",
                    height,
                    pending_hash,
                    block_hash,
                )
                self._pending_blocks[height] = block_data
            else:
                logger.info("Skipping duplicate pending block delivery: height=%s hash=%s", height, block_hash)
            return True
        if len(self._pending_blocks) >= _MAX_PENDING_BLOCKS:
            # Stale backlog: evict the lowest pending heights — they are the
            # furthest from confirming and the most likely to be superseded.
            for stale in sorted(self._pending_blocks)[: len(self._pending_blocks) - _MAX_PENDING_BLOCKS + 1]:
                self._pending_blocks.pop(stale, None)
            logger.warning("Pending block buffer full; evicted stalest heights, kept %s", len(self._pending_blocks))
        self._pending_blocks[height] = block_data
        return False

    def _drain_confirmed(self) -> list[dict[str, Any]]:
        """Pop pending blocks far enough behind the head to be final."""
        confirmed_below = self._head_height - self.settings.block_finality_depth
        ready: list[dict[str, Any]] = []
        for pending_height in sorted(self._pending_blocks):
            if pending_height > confirmed_below:
                break
            ready_block = self._pending_blocks.pop(pending_height)
            self._processed_heights[pending_height] = ready_block.get("hash")
            self._processed_heights.move_to_end(pending_height)
            while len(self._processed_heights) > _MAX_PROCESSED_HEIGHTS:
                self._processed_heights.popitem(last=False)
            ready.append(ready_block)
        return ready

    async def _act_on_block(self, block_data: dict[str, Any]) -> None:
        """Run the action triggers for one confirmed block."""
        event_type = "block"
        try:
            transactions = block_data.get("transactions", [])
            if transactions and self.settings.enable_coordinator_api_trigger:
                await self._trigger_coordinator_actions(block_data, transactions)
            if transactions and self.settings.enable_market_trigger:
                await self._trigger_market_actions(block_data, transactions)
            events_processed_total.labels(event_type=event_type, status="success").inc()
            logger.info(
                "Processed block event: height=%s hash=%s, txs=%s",
                block_data.get("height"),
                block_data.get("hash"),
                len(transactions),
            )
        except Exception as e:
            events_processed_total.labels(event_type=event_type, status="error").inc()
            logger.error("Error processing block event: %s", e, exc_info=True)

    async def handle_transaction_event(self, tx_data: dict[str, Any]) -> None:
        """Handle a transaction event."""
        event_type = "transaction"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.settings.enable_agent_daemon_trigger:
                    await self._trigger_agent_daemon_actions(tx_data)
                if self.settings.enable_coordinator_api_trigger:
                    await self._trigger_coordinator_transaction_actions(tx_data)
                events_processed_total.labels(event_type=event_type, status="success").inc()
                logger.info("Processed transaction event: hash=%s", tx_data.get("hash"))
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing transaction event: %s", e, exc_info=True)

    async def _trigger_coordinator_actions(self, block_data: dict[str, Any], transactions: list[Any]) -> None:
        """Trigger coordinator API actions based on block data."""
        if not self.coordinator_handler:
            return
        with action_execution_duration_seconds.labels(action_type="coordinator_api").time():
            try:
                await self.coordinator_handler.handle_block(block_data, transactions)
                actions_triggered_total.labels(action_type="coordinator_api").inc()
            except Exception as e:
                actions_failed_total.labels(action_type="coordinator_api").inc()
                logger.error("Error triggering coordinator API actions: %s", e, exc_info=True)

    async def _trigger_market_actions(self, block_data: dict[str, Any], transactions: list[Any]) -> None:
        """Trigger market actions based on block data."""
        if not self.market_handler:
            return
        with action_execution_duration_seconds.labels(action_type="market").time():
            try:
                await self.market_handler.handle_block(block_data, transactions)
                actions_triggered_total.labels(action_type="market").inc()
            except Exception as e:
                actions_failed_total.labels(action_type="market").inc()
                logger.error("Error triggering market actions: %s", e, exc_info=True)

    async def _trigger_agent_daemon_actions(self, tx_data: dict[str, Any]) -> None:
        """Trigger agent daemon actions based on transaction data."""
        if not self.agent_daemon_handler:
            return
        with action_execution_duration_seconds.labels(action_type="agent_daemon").time():
            try:
                await self.agent_daemon_handler.handle_transaction(tx_data)
                actions_triggered_total.labels(action_type="agent_daemon").inc()
            except Exception as e:
                actions_failed_total.labels(action_type="agent_daemon").inc()
                logger.error("Error triggering agent daemon actions: %s", e, exc_info=True)

    async def _trigger_coordinator_transaction_actions(self, tx_data: dict[str, Any]) -> None:
        """Trigger coordinator API actions based on transaction data."""
        if not self.coordinator_handler:
            return
        with action_execution_duration_seconds.labels(action_type="coordinator_api").time():
            try:
                await self.coordinator_handler.handle_transaction(tx_data)
                actions_triggered_total.labels(action_type="coordinator_api").inc()
            except Exception as e:
                actions_failed_total.labels(action_type="coordinator_api").inc()
                logger.error("Error triggering coordinator API transaction actions: %s", e, exc_info=True)

    async def handle_staking_event(self, event_log: dict[str, Any]) -> None:
        """Handle AgentStaking contract event."""
        event_type = "staking_event"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.agent_daemon_handler:
                    await self.agent_daemon_handler.handle_staking_event(event_log)
                events_processed_total.labels(event_type=event_type, status="success").inc()
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing staking event: %s", e, exc_info=True)

    async def handle_performance_event(self, event_log: dict[str, Any]) -> None:
        """Handle PerformanceVerifier contract event."""
        event_type = "performance_event"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.agent_daemon_handler:
                    await self.agent_daemon_handler.handle_performance_event(event_log)
                events_processed_total.labels(event_type=event_type, status="success").inc()
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing performance event: %s", e, exc_info=True)

    async def handle_market_event(self, event_log: dict[str, Any]) -> None:
        """Handle AgentServiceMarket contract event."""
        event_type = "market_event"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.market_handler:
                    await self.market_handler.handle_contract_event(event_log)
                events_processed_total.labels(event_type=event_type, status="success").inc()
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing market event: %s", e, exc_info=True)

    async def handle_bounty_event(self, event_log: dict[str, Any]) -> None:
        """Handle BountyIntegration contract event."""
        event_type = "bounty_event"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.agent_daemon_handler:
                    await self.agent_daemon_handler.handle_bounty_event(event_log)
                events_processed_total.labels(event_type=event_type, status="success").inc()
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing bounty event: %s", e, exc_info=True)

    async def handle_bridge_event(self, event_log: dict[str, Any]) -> None:
        """Handle CrossChainBridge contract event."""
        event_type = "bridge_event"
        events_received_total.labels(event_type=event_type).inc()
        with event_processing_duration_seconds.labels(event_type=event_type).time():
            try:
                if self.agent_daemon_handler:
                    await self.agent_daemon_handler.handle_bridge_event(event_log)
                events_processed_total.labels(event_type=event_type, status="success").inc()
            except Exception as e:
                events_processed_total.labels(event_type=event_type, status="error").inc()
                logger.error("Error processing bridge event: %s", e, exc_info=True)
