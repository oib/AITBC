"""Subscription client for follower nodes to receive block pushes from hub."""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import websockets
import websockets.exceptions
from sqlalchemy.exc import SQLAlchemyError

from .config import settings
from .database import session_scope
from .gossip import gossip_broker
from .logger import get_logger
from .metrics import metrics_registry, subscription_messages_received_total, subscription_reconnects_total
from .sync import ChainSync
from .sync_divergence import clear_divergence, report_divergence

from aitbc.async_tasks import create_task_with_logging
from aitbc.utils.time_utils import ExponentialBackoff

logger = get_logger(__name__)


class SubscriptionClient:
    """Client for follower nodes to subscribe to block pushes from hub."""

    def __init__(
        self,
        hub_url: str,
        node_id: str,
        chain_id: str,
        on_block: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ):
        self._hub_url = hub_url.rstrip("/")
        self._node_id = node_id
        self._chain_id = chain_id
        self._on_block = on_block
        self._transport = settings.subscription_transport
        self._lease_expiry = 0.0
        self._running = False
        self._client = httpx.AsyncClient(timeout=30.0)
        self._sync_mode = "pull"
        # Consecutive divergent rejections. The counter has to live here: ChainSync is rebuilt for
        # every pushed block, so its own _rejection_counts can never reach a threshold (V23-90).
        self._consecutive_divergence = 0
        # AUDIT-RETRY (#1576): reconnect delays grow exponentially with jitter
        # instead of a fixed 30s/5s sleep, so a hub outage does not produce a
        # lockstep retry storm across the fleet. Delays are capped; the loops
        # themselves stay alive for the life of the client.
        self._subscribe_backoff = ExponentialBackoff(base_delay=5.0, max_delay=30.0)
        self._ws_backoff = ExponentialBackoff(base_delay=5.0, max_delay=60.0)

    @staticmethod
    def _auth_headers() -> dict[str, str]:
        """X-API-Key header for the gated /rpc/subscribe and /rpc/heartbeat routes.

        The node unit loads /etc/aitbc/blockchain-secrets.env, so the key is
        present in the process env on fleet nodes. When unset the request goes
        out headerless and the hub answers 403 — the subscribe path then falls
        back to pull sync as before.
        """
        key = os.environ.get("BLOCKCHAIN_RPC_API_KEY")
        return {"X-API-Key": key} if key else {}

    async def start(self) -> None:
        """Start the subscription client."""
        if self._running:
            logger.warning("Subscription client already running, skipping start")
            return
        self._running = True
        logger.info(
            "Starting subscription client",
            extra={
                "transport": self._transport,
                "hub_url": self._hub_url,
                "node_id": self._node_id,
                "chain_id": self._chain_id,
            },
        )
        tasks = [
            create_task_with_logging(self._subscription_loop(), name="subscription_loop"),
            create_task_with_logging(self._heartbeat_loop(), name="subscription_heartbeat"),
        ]
        try:
            await asyncio.gather(*tasks)
        except (
            httpx.HTTPError,
            websockets.exceptions.WebSocketException,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            AttributeError,
            LookupError,
        ) as e:
            logger.error(
                "Subscription client error: %s",
                str(e),
                extra={"hub_url": self._hub_url, "node_id": self._node_id},
            )
        finally:
            self._running = False

    async def stop(self) -> None:
        """Stop the subscription client."""
        self._running = False
        await self._client.aclose()
        logger.info(
            "Subscription client stopped",
            extra={"node_id": self._node_id, "hub_url": self._hub_url, "sync_mode": self._sync_mode},
        )

    async def _subscribe(self) -> bool:
        """Register subscription with hub and get lease."""
        try:
            logger.info(
                "Attempting to subscribe to hub",
                extra={"hub_url": self._hub_url, "node_id": self._node_id, "transport": self._transport},
            )
            response = await self._client.post(
                f"{self._hub_url}/rpc/subscribe",
                json={"node_id": self._node_id, "transport": self._transport, "chain_id": self._chain_id},
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            data = response.json()
            self._lease_expiry = data.get("expiry", 0.0)
            lease_duration = data.get("lease_duration", 0)
            logger.info(
                "Successfully subscribed to hub",
                extra={
                    "hub_url": self._hub_url,
                    "node_id": self._node_id,
                    "lease_expiry": self._lease_expiry,
                    "lease_duration": lease_duration,
                    "transport": self._transport,
                },
            )
            self._set_sync_mode("push")
            return True
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, RuntimeError, OSError, LookupError) as e:
            logger.warning(
                "Failed to subscribe to hub: %s",
                str(e),
                extra={"hub_url": self._hub_url, "node_id": self._node_id},
            )
            self._set_sync_mode("pull")
            return False

    async def _heartbeat(self) -> bool:
        """Send heartbeat to extend lease."""
        try:
            # Send chain_id so a node following several chains renews only the
            # lease this client owns, not every lease it happens to hold.
            response = await self._client.post(
                f"{self._hub_url}/rpc/heartbeat",
                json={"node_id": self._node_id, "chain_id": self._chain_id},
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            data = response.json()
            self._lease_expiry = data.get("expiry", 0.0)
            lease_duration = data.get("lease_duration", 0)
            logger.debug(
                "Heartbeat successful",
                extra={
                    "hub_url": self._hub_url,
                    "node_id": self._node_id,
                    "lease_expiry": self._lease_expiry,
                    "lease_duration": lease_duration,
                },
            )
            return True
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # Lease is gone server-side — heartbeats can never succeed
                # again. Re-register instead of spinning on the dead lease.
                logger.warning(
                    "Lease not found on hub (404), re-registering",
                    extra={"hub_url": self._hub_url, "node_id": self._node_id},
                )
                return await self._subscribe()
            logger.warning(
                "Heartbeat failed (hub unreachable): %s",
                str(e),
                extra={"hub_url": self._hub_url, "node_id": self._node_id},
            )
            return False
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, RuntimeError, OSError, LookupError) as e:
            logger.warning(
                "Heartbeat failed (hub unreachable): %s",
                str(e),
                extra={"hub_url": self._hub_url, "node_id": self._node_id},
            )
            return False

    async def _subscription_loop(self) -> None:
        """Main subscription loop to receive blocks."""
        logger.info("Starting subscription loop", extra={"transport": self._transport, "hub_url": self._hub_url})
        while self._running:
            try:
                if not await self._subscribe():
                    logger.warning(
                        "Subscription failed, retrying with backoff",
                        extra={"hub_url": self._hub_url, "node_id": self._node_id, "transport": self._transport},
                    )
                    subscription_reconnects_total.labels(chain_id=self._chain_id, topic=f"blocks.{self._chain_id}").inc()
                    await asyncio.sleep(self._subscribe_backoff.next_delay())
                    continue
                self._subscribe_backoff.reset()
                if self._transport == "websocket":
                    await self._receive_via_websocket()
                elif self._transport == "http":
                    await self._receive_via_http_poll()
                elif self._transport == "redis":
                    await self._receive_via_redis()
                else:
                    logger.error(
                        "Unknown transport configured",
                        extra={"transport": self._transport, "node_id": self._node_id},
                    )
                    await asyncio.sleep(30)
            except (
                httpx.HTTPError,
                websockets.exceptions.WebSocketException,
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                AttributeError,
                LookupError,
            ) as e:
                logger.error(
                    "Subscription loop error: %s",
                    str(e),
                    extra={"hub_url": self._hub_url, "node_id": self._node_id},
                )
                self._set_sync_mode("pull")
                await asyncio.sleep(self._subscribe_backoff.next_delay())

    async def _heartbeat_loop(self) -> None:
        """Heartbeat loop to extend lease."""
        logger.info("Starting heartbeat loop", extra={"node_id": self._node_id, "hub_url": self._hub_url})
        # MEM-HYGIENE-DEPS-1 (#3861): ChainSync owns an httpx.AsyncClient, so
        # constructing one per heartbeat leaked a client every interval
        # (~1-2k objects/day, never aclose()d). Build it lazily once and reuse
        # it — only get_sync_status() is called here, which never touches the
        # HTTP client. Closed in the finally below on loop exit.
        sync: ChainSync | None = None
        try:
            while self._running:
                try:
                    await asyncio.sleep(settings.heartbeat_interval)
                    now = time.time()
                    time_until_expiry = self._lease_expiry - now
                    if self._lease_expiry > 0:
                        local_height = -1
                        try:
                            if sync is None:
                                sync = ChainSync(
                                    session_factory=lambda cid=self._chain_id: session_scope(cid),
                                    chain_id=self._chain_id,
                                )
                            local_height = sync.get_sync_status().get("head_height", -1)
                        except (
                            ImportError,
                            SQLAlchemyError,
                            OSError,
                            ValueError,
                            TypeError,
                            RuntimeError,
                            AttributeError,
                            LookupError,
                        ) as e:
                            logger.debug("Failed to get local height for heartbeat: %s", e)
                        logger.info(
                            "Lease status",
                            extra={
                                "node_id": self._node_id,
                                "local_height": local_height,
                                "sync_mode": self._sync_mode,
                                "lease_remaining_seconds": int(time_until_expiry),
                            },
                        )
                        metrics_registry.set_gauge("lease_remaining_seconds", time_until_expiry)
                    if time_until_expiry < settings.lease_renewal_threshold:
                        logger.warning(
                            "Lease expiring soon, renewing",
                            extra={
                                "node_id": self._node_id,
                                "lease_remaining_seconds": time_until_expiry,
                                "threshold": settings.lease_renewal_threshold,
                            },
                        )
                        if not await self._heartbeat():
                            logger.warning(
                                "Heartbeat failed, switching to pull mode",
                                extra={"node_id": self._node_id, "hub_url": self._hub_url},
                            )
                            self._set_sync_mode("pull")
                except (OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
                    logger.error(
                        "Heartbeat loop error: %s",
                        str(e),
                        extra={"node_id": self._node_id, "hub_url": self._hub_url},
                    )
        finally:
            if sync is not None:
                try:
                    await sync.close()
                except (OSError, RuntimeError, ValueError, TypeError) as e:
                    logger.debug("Failed to close heartbeat ChainSync client: %s", e)

    async def _receive_via_websocket(self) -> None:
        """Receive blocks via WebSocket."""
        ws_url = self._hub_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url}/rpc/subscribe/ws"
        logger.info(
            "Connecting to WebSocket",
            extra={"ws_url": ws_url, "hub_url": self._hub_url, "node_id": self._node_id},
        )
        while self._running:
            try:
                async with websockets.connect(ws_url, ping_interval=20, ping_timeout=30, close_timeout=10) as websocket:
                    logger.info(
                        "WebSocket connected successfully",
                        extra={"ws_url": ws_url, "node_id": self._node_id, "hub_url": self._hub_url},
                    )
                    self._ws_backoff.reset()
                    self._set_sync_mode("push")
                    import json

                    # #1702: the hub now requires the same peer key the REST
                    # lease routes use — without it the subscribe/ws handshake
                    # is refused. The key travels inside the WS message (there
                    # is no header channel on a websocket).
                    subscribe_msg = {
                        "node_id": self._node_id,
                        "chain_id": self._chain_id,
                        "transport": "websocket",
                    }
                    api_key = os.environ.get("BLOCKCHAIN_RPC_API_KEY")
                    if api_key:
                        subscribe_msg["api_key"] = api_key
                    await websocket.send(json.dumps(subscribe_msg))
                    logger.debug("WebSocket subscription message sent", extra={"node_id": self._node_id})
                    async for message in websocket:
                        try:
                            if isinstance(message, str):
                                block_data = json.loads(message)
                            else:
                                block_data = message
                            if not isinstance(block_data, dict) or "height" not in block_data:
                                logger.debug(
                                    "Skipping non-block message",
                                    extra={
                                        "message_type": type(block_data).__name__,
                                        "keys": list(block_data.keys()) if isinstance(block_data, dict) else None,
                                    },
                                )
                                continue
                            subscription_messages_received_total.labels(
                                chain_id=self._chain_id,
                                topic=f"blocks.{self._chain_id}",
                            ).inc()
                            await self._import_block(block_data)
                        except (
                            SQLAlchemyError,
                            OSError,
                            ValueError,
                            TypeError,
                            RuntimeError,
                            AttributeError,
                            LookupError,
                        ) as e:
                            logger.error(
                                "Error processing WebSocket message: %s",
                                str(e),
                                extra={"node_id": self._node_id},
                            )
            except websockets.exceptions.ConnectionClosed as e:
                if e.rcvd is not None and e.rcvd.code == 1008:
                    # Policy violation = no valid lease. Retrying the socket
                    # reuses the same missing lease (infinite 1008 loop) —
                    # return so the outer loop re-registers via _subscribe().
                    logger.warning(
                        "WebSocket closed 1008 (no valid lease), returning to re-register",
                        extra={"ws_url": ws_url, "node_id": self._node_id},
                    )
                    subscription_reconnects_total.labels(chain_id=self._chain_id, topic=f"blocks.{self._chain_id}").inc()
                    self._set_sync_mode("pull")
                    break
                logger.warning(
                    "WebSocket connection closed, reconnecting",
                    extra={"ws_url": ws_url, "node_id": self._node_id, "error": str(e)},
                )
                subscription_reconnects_total.labels(chain_id=self._chain_id, topic=f"blocks.{self._chain_id}").inc()
                self._set_sync_mode("pull")
                await asyncio.sleep(self._ws_backoff.next_delay())
            except (
                websockets.exceptions.WebSocketException,
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                AttributeError,
                LookupError,
            ) as e:
                logger.warning(
                    "WebSocket connection error, falling back to pull: %s",
                    str(e),
                    extra={"ws_url": ws_url, "node_id": self._node_id},
                )
                subscription_reconnects_total.labels(chain_id=self._chain_id, topic=f"blocks.{self._chain_id}").inc()
                self._set_sync_mode("pull")
                await asyncio.sleep(self._ws_backoff.next_delay())
                break

    async def _receive_via_http_poll(self) -> None:
        """Receive blocks via HTTP long-polling (placeholder for future implementation)."""
        logger.warning(
            "HTTP long-poll transport not yet implemented, falling back to pull",
            extra={"node_id": self._node_id, "hub_url": self._hub_url},
        )
        self._set_sync_mode("pull")
        await asyncio.sleep(30)

    async def _receive_via_redis(self) -> None:
        """Receive blocks via Redis pub/sub (existing gossip mechanism)."""
        try:
            topic = f"blocks.{self._chain_id}"
            logger.info(
                "Subscribing to Redis topic",
                extra={"topic": topic, "node_id": self._node_id, "chain_id": self._chain_id},
            )
            block_sub = await gossip_broker.subscribe(topic)
            logger.info(
                "Successfully subscribed to Redis topic",
                extra={"topic": topic, "node_id": self._node_id},
            )
            async for block_data in block_sub:
                if not self._running:
                    break
                if isinstance(block_data, str):
                    import json

                    block_data = json.loads(block_data)
                subscription_messages_received_total.labels(
                    chain_id=self._chain_id,
                    topic=f"blocks.{self._chain_id}",
                ).inc()
                await self._import_block(block_data)
        # pluggable gossip broker subscribe surface is untyped
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Redis subscription error: %s",
                str(e),
                extra={"topic": f"blocks.{self._chain_id}", "node_id": self._node_id},
            )
            self._set_sync_mode("pull")

    async def _import_block(self, block_data: dict[str, Any]) -> None:
        """Import a received block."""
        block_height = block_data.get("height")
        block_hash = block_data.get("hash")
        try:
            if self._on_block:
                logger.debug(
                    "Delivering block via push",
                    extra={
                        "height": block_height,
                        "hash": block_hash,
                        "node_id": self._node_id,
                        "chain_id": self._chain_id,
                    },
                )
                await self._on_block(block_data)
                return

            # Legacy fallback: import directly when no manager callback is set.
            logger.debug(
                "Importing block via push",
                extra={
                    "height": block_height,
                    "hash": block_hash,
                    "node_id": self._node_id,
                    "chain_id": self._chain_id,
                    "sync_mode": "push",
                },
            )
            sync = ChainSync(session_factory=lambda chain_id=self._chain_id: session_scope(chain_id), chain_id=self._chain_id)
            # State-root validation is now reliable after the state-root computation
            # and pre-registered transaction fixes. Push imports validate the block
            # state root against the local DB before accepting.
            # #1290: import_block is synchronous sqlite work — run it off the
            # event loop so a write-lock wait cannot stall subscriptions.
            result = await asyncio.to_thread(
                sync.import_block,
                block_data,
                transactions=block_data.get("transactions"),
                skip_state_root_validation=not settings.sync_state_root_validation_enabled,
            )
            if result.accepted:
                logger.info(
                    "Block imported via push sync",
                    extra={
                        "height": block_height,
                        "hash": block_hash,
                        "sync_mode": "push",
                    },
                )
                metrics_registry.increment("subscription_blocks_received_total")
                if self._consecutive_divergence:
                    self._consecutive_divergence = 0
                    clear_divergence(self._chain_id)
            else:
                # The reason belongs in the message, not only in `extra`: the deployed formatter
                # drops `extra`, which is how 2,787 rejections over two days read as one
                # indistinguishable line whatever their cause (V23-90).
                logger.warning(
                    "Block import rejected at height %s: %s",
                    block_height,
                    result.reason,
                    extra={
                        "height": block_height,
                        "hash": block_hash,
                        "reason": result.reason,
                        "diverged": result.diverged,
                        "proposer": block_data.get("proposer", "unknown"),
                        "node_id": self._node_id,
                    },
                )
                if result.diverged:
                    self._consecutive_divergence += 1
                    threshold = getattr(settings, "divergence_after_rejections", 3)
                    if self._consecutive_divergence >= threshold:
                        div = sync.detect_divergence(self._hub_url, block_height or -1, block_hash or "")
                        if div is not None:
                            report_divergence(self._chain_id, div)
                else:
                    self._consecutive_divergence = 0
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError) as e:
            logger.error(
                "Failed to import block %s: %s",
                block_data.get("height", "?"),
                str(e),
                extra={
                    "hash": block_data.get("hash"),
                    "node_id": self._node_id,
                },
            )

    def _set_sync_mode(self, mode: str) -> None:
        """Set and log sync mode."""
        if self._sync_mode != mode:
            old_mode = self._sync_mode
            self._sync_mode = mode
            logger.info(
                "Sync mode changed",
                extra={
                    "old_mode": old_mode,
                    "new_mode": mode,
                    "node_id": self._node_id,
                    "hub_url": self._hub_url,
                },
            )
            metrics_registry.set_gauge("sync_mode", 1.0 if mode == "push" else 0.0)

    def get_lease_remaining(self) -> int:
        """Get remaining lease time in seconds."""
        return int(max(0, self._lease_expiry - time.time()))

    def get_sync_mode(self) -> str:
        """Get current sync mode."""
        return self._sync_mode

    @property
    def chain_id(self) -> str:
        """Chain ID this client subscribes to."""
        return self._chain_id

    @property
    def hub_url(self) -> str:
        """Hub URL this client connects to."""
        return self._hub_url

    @property
    def is_connected(self) -> bool:
        """Whether the client is actively running (connected)."""
        return self._running
