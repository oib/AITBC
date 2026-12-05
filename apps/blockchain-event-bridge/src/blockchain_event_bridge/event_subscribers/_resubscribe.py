"""Gossip subscription recovery helpers (#1650)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class GossipReadOutcome:
    kind: Literal["message", "retry", "cancelled"]
    subscription: Any
    message: dict[str, Any] | None = None


def close_subscription(subscription: Any) -> None:
    if subscription is None:
        return
    try:
        subscription.close()
    # subscription close containment
    except Exception as exc:  # noqa: BLE001
        logger.debug("Ignoring error while closing gossip subscription: %s", exc)


async def resubscribe(
    broker: Any,
    topic: str,
    subscription: Any,
    *,
    max_queue_size: int = 100,
) -> Any:
    """Drop a stale subscription handle and open a fresh one."""
    close_subscription(subscription)
    logger.warning("Resubscribing to gossip topic %s", topic)
    return await broker.subscribe(topic, max_queue_size=max_queue_size)


async def read_gossip_with_recovery(
    broker: Any,
    topic: str,
    subscription: Any,
    *,
    label: str,
    max_queue_size: int = 100,
    idle_timeout: float | None = None,
) -> GossipReadOutcome:
    """Read one gossip message, resubscribing when the handle is dead (#1650).

    ``idle_timeout`` bounds a single ``get()`` wait: a mesh leg whose Redis
    backend ended waits on its queue forever without ever raising, so an
    idle subscriber would hang silently (#3750). A timeout takes the same
    resubscribe path as a read error.
    """
    try:
        if subscription is None:
            raise RuntimeError(f"{label} subscription not initialized")
        if idle_timeout is not None:
            message = await asyncio.wait_for(subscription.get(), timeout=idle_timeout)
        else:
            message = await subscription.get()
        return GossipReadOutcome("message", subscription, message)
    except asyncio.CancelledError:
        logger.info("%s event subscriber cancelled", label)
        return GossipReadOutcome("cancelled", subscription)
    except Exception as exc:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            logger.warning(
                "%s gossip subscription idle for >%.0fs; resubscribing to %s",
                label,
                idle_timeout or 0,
                topic,
            )
        else:
            logger.error("%s subscription read failed: %s", label, exc, exc_info=True)
        if broker is not None and topic:
            try:
                subscription = await resubscribe(broker, topic, subscription, max_queue_size=max_queue_size)
            except Exception as sub_err:
                logger.error("%s subscription resubscribe failed: %s", label, sub_err, exc_info=True)
        await asyncio.sleep(1)
        return GossipReadOutcome("retry", subscription)
