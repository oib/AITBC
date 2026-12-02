"""Gossip broker package.

#3857 (MEM-GOSSIP-LAZY-IMPORTS-1): the concrete backend classes
(``BroadcastGossipBackend``, ``MeshGossipBackend``,
``WebsocketGossipBackend``) are re-exported lazily — their modules pull in
``redis``/``websockets`` which most processes never need. Accessing them
here resolves through ``aitbc_chain.gossip.broker.__getattr__`` on first
use, exactly as a direct ``aitbc_chain.gossip.broker`` import would.
"""

from .broker import (
    GossipBackend,
    GossipBroker,
    InMemoryGossipBackend,
    TopicSubscription,
    create_backend,
    gossip_broker,
)

__all__ = [
    "BroadcastGossipBackend",
    "GossipBackend",
    "GossipBroker",
    "InMemoryGossipBackend",
    "MeshGossipBackend",
    "TopicSubscription",
    "WebsocketGossipBackend",
    "create_backend",
    "gossip_broker",
]


def __getattr__(name: str):
    """Resolve lazily-imported backend classes via the broker module."""
    from . import broker

    return getattr(broker, name)
