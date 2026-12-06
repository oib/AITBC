"""
Chain Synchronization Service
Keeps blockchain nodes synchronized by sharing blocks via P2P and Redis gossip
"""

import asyncio
import os
from typing import Any

import httpx

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging
from aitbc.network import SharedHttpClient

logger = get_logger("chain_sync")

_redis_error_types_cache: tuple[type[BaseException], ...] | None = None


def _redis_error_types() -> tuple[type[BaseException], ...]:
    """``(redis.exceptions.RedisError,)`` when redis is importable, else ``()``.

    Resolved lazily inside except expressions (#3884): importing
    ``redis.exceptions`` at module top pulls the whole redis-py stack into
    every importer, including processes that never connect. A real
    ``RedisError`` can only be raised by a call that already imported redis,
    so resolving the type here keeps that cost off the import path.
    """
    global _redis_error_types_cache
    if _redis_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _redis_error_types_cache = ()
        else:
            _redis_error_types_cache = (RedisError,)
    return _redis_error_types_cache


try:
    from .config import settings as chain_settings
except ImportError:

    class Settings:
        blockchain_monitoring_interval_seconds = 10

    chain_settings = Settings()  # type: ignore


class ChainSyncService:
    def __init__(
        self,
        redis_url: str,
        node_id: str,
        rpc_port: int = 8202,
        leader_host: str | None = None,
        source_host: str = "127.0.0.1",
        source_port: int | None = None,
        import_host: str = "127.0.0.1",
        import_port: int | None = None,
        chain_id: str = "",
    ):
        self.redis_url = redis_url
        self.node_id = node_id
        self.rpc_port = rpc_port
        self.leader_host = leader_host
        self.source_host = source_host
        self.source_port = source_port or rpc_port
        self.import_host = import_host
        self.import_port = import_port or rpc_port
        self.chain_id = chain_id or getattr(chain_settings, "chain_id", "") or os.getenv("CHAIN_ID", "")
        self._stop_event = asyncio.Event()
        self._redis: Any = None
        self._receiver_ready = asyncio.Event()

    async def start(self) -> None:
        """Start chain synchronization service"""
        logger.info("Starting chain sync service for node %s", self.node_id)
        try:
            import redis.asyncio as redis

            self._redis = redis.from_url(self.redis_url)
            await self._redis.ping()
            logger.info("Connected to Redis for chain sync")
        except (ImportError, OSError, ValueError) + _redis_error_types() as e:
            logger.error("Failed to connect to Redis: %s", e)
            return
        receive_task = create_task_with_logging(self._receive_blocks(), name="chain_sync_receive_blocks")
        await self._receiver_ready.wait()
        broadcast_task = create_task_with_logging(self._broadcast_blocks(), name="chain_sync_broadcast_blocks")
        try:
            await self._stop_event.wait()
        finally:
            broadcast_task.cancel()
            receive_task.cancel()
            await asyncio.gather(broadcast_task, receive_task, return_exceptions=True)
        if self._redis:
            await self._redis.close()

    async def stop(self) -> None:
        """Stop chain synchronization service"""
        logger.info("Stopping chain sync service")
        # asyncio.Event.set() is synchronous
        self._stop_event.set()  # ratchet: unawaited-async

    async def _get_import_head_height(self) -> int:
        """Get the current height on the local import target."""
        try:
            resp = await SharedHttpClient.get(
                f"http://{self.import_host}:{self.import_port}/rpc/head", params={"chain_id": self.chain_id}
            )
            if resp.status_code == 200:
                head_data = resp.json()
                return int(head_data.get("height", 0))
            if resp.status_code == 404:
                return -1
            logger.warning("Failed to get import head height: RPC returned status %s", resp.status_code)
        except (httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning("Failed to get import head height: %s", e)
        return -1

    async def _broadcast_pending_blocks(self, last_broadcast_height: int) -> int:
        """Fetch the remote head and broadcast any new local blocks.

        Returns the updated broadcast baseline. Raises on non-200 responses
        so the caller's retry loop handles backoff.
        """
        resp = await SharedHttpClient.get(
            f"http://{self.source_host}:{self.source_port}/rpc/head", params={"chain_id": self.chain_id}
        )
        if resp.status_code == 200:
            head_data = resp.json()
            current_height: int = head_data.get("height", 0)
            if current_height > last_broadcast_height:
                for height in range(last_broadcast_height + 1, current_height + 1):
                    block_data = await self._get_block_by_height(height)
                    if block_data:
                        await self._broadcast_block(block_data)
                logger.info("Broadcasted blocks up to height %s", current_height)
                return current_height
            return last_broadcast_height
        if resp.status_code == 429:
            raise RuntimeError("rate_limit")
        raise RuntimeError(f"RPC returned status {resp.status_code}")

    async def _broadcast_blocks(self) -> None:
        """Broadcast local blocks to other nodes"""
        last_broadcast_height = -1
        retry_count = 0
        max_retries = 5
        base_delay = chain_settings.blockchain_monitoring_interval_seconds
        while not self._stop_event.is_set():
            try:
                if last_broadcast_height < 0:
                    last_broadcast_height = await self._get_import_head_height()
                    logger.info("Initialized sync baseline at height %s for node %s", last_broadcast_height, self.node_id)
                last_broadcast_height = await self._broadcast_pending_blocks(last_broadcast_height)
                retry_count = 0
            except (httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                retry_count += 1
                if str(e) == "rate_limit":
                    delay = base_delay * 30
                    logger.warning("RPC rate limited, retrying in %ss", delay)
                    await asyncio.sleep(delay)
                    continue
                if retry_count <= max_retries:
                    delay = base_delay * 2 ** (retry_count - 1)
                    logger.warning(
                        "RPC connection failed (attempt %s/%s), retrying in %ss: %s", retry_count, max_retries, delay, e
                    )
                    await asyncio.sleep(delay)
                    continue
                else:
                    logger.error("RPC connection failed after %s attempts, waiting %ss: %s", max_retries, base_delay * 10, e)
                    await asyncio.sleep(base_delay * 10)
                    retry_count = 0
            await asyncio.sleep(base_delay)

    async def _receive_blocks(self) -> None:
        """Receive blocks from other nodes via Redis"""
        if not self._redis:
            return
        pubsub = self._redis.pubsub()
        channel = f"blocks.{self.chain_id}" if self.chain_id else "blocks"
        await pubsub.subscribe(channel)
        # asyncio.Event.set() is synchronous
        self._receiver_ready.set()  # ratchet: unawaited-async
        logger.info("Subscribed to block broadcasts on channel: %s", channel)
        # Poll with get_message(timeout=...) instead of listen(): listen()
        # blocks on the socket until a message arrives, so a silently-dead
        # connection left the loop parked forever and stop() could not take
        # effect (#1535). Same pattern as gossip/backends/broadcast.py.
        try:
            while not self._stop_event.is_set():
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
                if message is None or message["type"] != "message":
                    continue
                try:
                    from .network.compression import decode_payload

                    block_data = decode_payload(message["data"])
                    await self._import_block(block_data)
                # per-message isolation: one bad payload must not kill the subscription
                except Exception as e:  # noqa: BLE001
                    logger.error("Error processing received block: %s", e)
        finally:
            try:
                await pubsub.aclose()
            # close failure during teardown is harmless
            except Exception as e:  # noqa: BLE001
                logger.debug("pubsub close failed: %s", type(e).__name__)

    async def _get_block_by_height(self, height: int) -> dict[str, Any] | None:
        """Get block data by height from local RPC"""
        try:
            resp = await SharedHttpClient.get(
                f"http://{self.source_host}:{self.source_port}/rpc/blocks-range?start={height}&end={height}"
            )
            if resp.status_code == 200:
                blocks_data = resp.json()
                blocks = blocks_data.get("blocks", [])
                block = blocks[0] if blocks else None
                return block
        except (httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error getting block %s: %s", height, e)
        return None

    async def _broadcast_block(self, block_data: dict[str, Any]) -> None:
        """Broadcast block to other nodes via Redis"""
        if not self._redis:
            return
        try:
            from .network.compression import encode_payload

            payload = encode_payload(block_data)
            # Must match the channel _receive_blocks() subscribes to, or nodes
            # broadcast into a channel none of their peers is listening on.
            channel = f"blocks.{self.chain_id}" if self.chain_id else "blocks"
            await self._redis.publish(channel, payload)
            logger.info("Broadcasted block %s on channel %s", block_data.get("height"), channel)
        except _redis_error_types() + (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error broadcasting block: %s", e)

    async def _import_block(self, block_data: dict[str, Any]) -> None:
        """Import block from another node"""
        try:
            if block_data.get("proposer") == self.node_id:
                return
            if "chain_id" not in block_data and self.chain_id:
                block_data["chain_id"] = self.chain_id
            target_host = self.import_host
            target_port = self.import_port
            max_retries = 3
            base_delay = 1
            for attempt in range(max_retries):
                try:
                    resp = await SharedHttpClient.post(f"http://{target_host}:{target_port}/rpc/importBlock", json=block_data)
                    if resp.status_code == 200:
                        result = resp.json()
                        if result.get("accepted") or result.get("success"):
                            logger.info("Imported block %s from %s", block_data.get("height"), block_data.get("proposer"))
                        else:
                            logger.info("Rejected block %s: %s", block_data.get("height"), result.get("reason"))
                        return
                    else:
                        body = resp.text
                        raise RuntimeError(f"HTTP {resp.status_code}: {body}")
                except (httpx.HTTPError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                    if attempt < max_retries - 1:
                        delay = base_delay * 2**attempt
                        logger.warning(
                            "Import failed (attempt %s/%s), retrying in %ss: %s", attempt + 1, max_retries, delay, e
                        )
                        await asyncio.sleep(delay)
                    else:
                        logger.error(
                            "Failed to import block %s after %s attempts: %s", block_data.get("height"), max_retries, e
                        )
                        return
        # import boundary must log any per-block failure (payload may be non-dict)
        except Exception as e:  # noqa: BLE001
            logger.error("Error importing block: %s", e)


async def run_chain_sync(
    redis_url: str,
    node_id: str,
    rpc_port: int = 8202,
    leader_host: str | None = None,
    source_host: str = "127.0.0.1",
    source_port: int | None = None,
    import_host: str = "127.0.0.1",
    import_port: int | None = None,
    chain_id: str = "",
) -> None:
    """Run chain synchronization service"""
    service = ChainSyncService(
        redis_url=redis_url,
        node_id=node_id,
        rpc_port=rpc_port,
        leader_host=leader_host,
        source_host=source_host,
        source_port=source_port,
        import_host=import_host,
        import_port=import_port,
        chain_id=chain_id,
    )
    await service.start()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="AITBC Chain Synchronization Service")
    parser.add_argument("--redis", default="redis://localhost:6379", help="Redis URL")
    parser.add_argument("--node-id", required=True, help="Node identifier")
    parser.add_argument("--rpc-port", type=int, default=8202, help="RPC port")
    parser.add_argument("--leader-host", help="Leader node host (for followers)")
    parser.add_argument("--source-host", default="127.0.0.1", help="Host to poll for head/blocks")
    parser.add_argument("--source-port", type=int, help="Port to poll for head/blocks")
    parser.add_argument("--import-host", default="127.0.0.1", help="Host to import blocks into")
    parser.add_argument("--import-port", type=int, help="Port to import blocks into")
    parser.add_argument("--chain-id", default="", help="Chain ID to sync (from CHAIN_ID env var)")
    args = parser.parse_args()
    try:
        asyncio.run(
            run_chain_sync(
                args.redis,
                args.node_id,
                args.rpc_port,
                args.leader_host,
                args.source_host,
                args.source_port,
                args.import_host,
                args.import_port,
                args.chain_id,
            )
        )
    except KeyboardInterrupt:
        logger.info("Chain sync service stopped by user")


if __name__ == "__main__":
    main()
