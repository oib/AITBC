from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from ..config import settings
from ..metrics import metrics_registry
from ..network.compression import decode_payload, encode_payload
from .gossip_auth import gossip_topic_class


# Topics this node itself uses, as ``<prefix>.<chain_id>`` over its served
# chains (plus the bare roots). Everything else is collapsed to a class bucket
# before it reaches a metric name or label (#1250).
_OWN_TOPIC_ROOTS = ("blocks", "pbft", "consensus", "transactions", "status", "mempool")
_OWN_TOPIC_PREFIXES = (
    "blocks",
    "transactions",
    "status",
    "mempool",
    "pbft.pre_prepare",
    "pbft.prepare",
    "pbft.commit",
    "consensus.attest_request",
    "consensus.attest_response",
)


def _known_chain_ids() -> frozenset[str]:
    ids = set(settings.served_chain_ids())
    ids.update(settings.gossip_backend_map())
    if settings.chain_id:
        ids.add(settings.chain_id)
    return frozenset(ids)


def bounded_topic_label(topic: str) -> str:
    """Return a metric-safe, bounded label for a gossip topic (#1250).

    ``gossip_publications_topic_<t>``, ``gossip_queue_size_<t>``,
    ``gossip_subscribers_topic_<t>`` and the ``topic`` label of
    ``blockchain_gossip_messages_published_total`` used the raw topic string,
    which a remote caller chooses: ``is_public_topic`` admits any dotted
    subtopic of ``status``/``transactions``/``mempool``, so every new
    subtopic minted new series in the process-lifetime registry (never
    removed) and in the ``/metrics`` output. Only the node's own topics keep
    their exact name (alerts such as ``gossip_mesh_publications_topic_blocks_bc_2``
    depend on it): a bare root, or ``<known prefix>.<served chain id>``.
    Everything else collapses to ``other.<class>`` with
    ``class in public|blocks|pbft|consensus|other``, so the keyspace is
    bounded by (own topics x served chains) + 5.
    """
    if topic in _OWN_TOPIC_ROOTS:
        return topic
    prefix, sep, chain = topic.rpartition(".")
    if sep and prefix in _OWN_TOPIC_PREFIXES and chain in _known_chain_ids():
        return topic
    return f"other.{gossip_topic_class(topic)}"


def _increment_publication(metric_prefix: str, topic: str) -> None:
    metrics_registry.increment(f"{metric_prefix}_total")
    metrics_registry.increment(f"{metric_prefix}_topic_{bounded_topic_label(topic)}")


def _set_queue_gauge(topic: str, size: int) -> None:
    metrics_registry.set_gauge(f"gossip_queue_size_{bounded_topic_label(topic)}", float(size))


# Subscriber-gauge labels emitted so far, so a bucket whose last topic is gone
# is zeroed instead of keeping a stale value. Bounded like the labels.
_subscriber_labels: set[str] = set()


def _update_subscriber_metrics(topics: dict[str, list[asyncio.Queue[Any]]]) -> None:
    counts: dict[str, int] = {}
    for topic, queues in topics.items():
        label = bounded_topic_label(topic)
        counts[label] = counts.get(label, 0) + len(queues)
    for label in _subscriber_labels - counts.keys():
        metrics_registry.set_gauge(f"gossip_subscribers_topic_{label}", 0.0)
    for label, count in counts.items():
        metrics_registry.set_gauge(f"gossip_subscribers_topic_{label}", float(count))
    _subscriber_labels.update(counts)
    total = sum(len(queues) for queues in topics.values())
    metrics_registry.set_gauge("gossip_subscribers_total", float(total))


def _clear_topic_metrics(topic: str) -> None:
    label = bounded_topic_label(topic)
    # A collapsed bucket is shared by many topics; the caller's following
    # ``_update_subscriber_metrics`` recomputes it, so only an own topic
    # (exclusively this label) is zeroed here.
    if not label.startswith("other."):
        metrics_registry.set_gauge(f"gossip_subscribers_topic_{label}", 0.0)
    _set_queue_gauge(topic, 0)


def _message_id(topic: str, message: Any) -> str:
    """Deterministic identifier for a (topic, message) pair.

    Used for publish-side dedup in ``GossipBroker``, echo suppression in the
    websocket backend and receive-side dedup in the mesh backend, so the same
    message arriving over several links is recognised as one.

    * An explicit ``id`` field is always the identity.
    * ``hash`` is the identity only on ``blocks*`` topics, where it is the block
      hash. On other topics ``hash`` is a *reference* (attestation responses and
      PBFT messages all quote the block they vote on) and several distinct
      messages from different validators legitimately share it - keying on it
      there silently dropped all but the first attestation.
    * Everything else hashes its canonical JSON encoding.
    """
    if isinstance(message, dict):
        if "id" in message:
            return f"{topic}:{message['id']}"
        if "hash" in message and topic.split(".", 1)[0] == "blocks":
            return f"{topic}:{message['hash']}"
    payload = json.dumps(message, sort_keys=True, default=str)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{topic}:{digest}"


# --- per-message derived-artifact cache (#3874, MEM-GOSSIP-SERIAL-1) ---------
#
# ``GossipBroker.publish`` hands the SAME message object to every peer
# backend and every subscriber queue, so deriving the message id, the
# websocket wire serialization and the RPC ``send_json`` text once per
# object — instead of once per consumer — removes the per-peer /
# per-subscriber serialization and digest churn on multi-hundred-KB block
# gossip payloads.
#
# Entries are keyed by ``id(message)`` and hold a strong reference, so the
# id cannot be recycled while an entry lives. Callers must not mutate a
# message while it is in flight through the gossip fan-out (nothing in the
# gossip path does); a mutated object would keep serving the artifacts
# derived from its first-seen state until the entry expires.


class _MessageArtifacts:
    """Memoized derivations of one in-flight gossip message object."""

    __slots__ = ("message", "event_ids", "wire", "rpc_text", "ts")

    def __init__(self, message: Any) -> None:
        self.message = message
        self.event_ids: dict[str, str] = {}
        self.wire: str | None = None
        self.rpc_text: str | None = None
        self.ts = time.monotonic()


_MESSAGE_ARTIFACTS_MAX_ENTRIES = 2048
_MESSAGE_ARTIFACTS_TTL_SECONDS = 30.0
# Serialized payloads dominate retained memory; bound their total so a burst
# of large block messages cannot pin the heap. Fan-out completes in
# milliseconds, so the TTL — not the budget — is the real lifetime bound.
_MESSAGE_ARTIFACTS_MAX_PAYLOAD_BYTES = 64 * 1024 * 1024

_message_artifacts: OrderedDict[int, _MessageArtifacts] = OrderedDict()
_message_artifacts_payload_bytes = 0


def _artifacts_payload_size(entry: _MessageArtifacts) -> int:
    return sys.getsizeof(entry.wire or "") + sys.getsizeof(entry.rpc_text or "")


def _evict_message_artifacts() -> None:
    global _message_artifacts_payload_bytes
    now = time.monotonic()
    for key, entry in list(_message_artifacts.items()):
        if now - entry.ts > _MESSAGE_ARTIFACTS_TTL_SECONDS:
            _message_artifacts_payload_bytes -= _artifacts_payload_size(entry)
            del _message_artifacts[key]
    while _message_artifacts and (
        len(_message_artifacts) > _MESSAGE_ARTIFACTS_MAX_ENTRIES
        or _message_artifacts_payload_bytes > _MESSAGE_ARTIFACTS_MAX_PAYLOAD_BYTES
    ):
        _, entry = _message_artifacts.popitem(last=False)
        _message_artifacts_payload_bytes -= _artifacts_payload_size(entry)


def _artifacts_for(message: Any) -> _MessageArtifacts:
    key = id(message)
    entry = _message_artifacts.get(key)
    if entry is not None and entry.message is message:
        entry.ts = time.monotonic()
        _message_artifacts.move_to_end(key)
        return entry
    entry = _MessageArtifacts(message)
    _message_artifacts[key] = entry
    _message_artifacts.move_to_end(key)
    _evict_message_artifacts()
    return entry


def _artifact_text(entry: _MessageArtifacts, field: str, compute: Callable[[], str]) -> str:
    """Return the memoized text for ``field``, computing + accounting on miss."""
    global _message_artifacts_payload_bytes
    value: str | None = getattr(entry, field)
    if value is None:
        value = compute()
        setattr(entry, field, value)
        _message_artifacts_payload_bytes += sys.getsizeof(value)
        _evict_message_artifacts()
    return value


def _cached_message_id(topic: str, message: Any) -> str:
    """``_message_id`` memoized per (topic, message object).

    Identical result to ``_message_id`` — only the derivation is shared, so
    broker dedup, peer-publish telemetry, ack bookkeeping and RPC echo
    records all key on the same id without re-digesting per consumer.
    """
    entry = _artifacts_for(message)
    event_id = entry.event_ids.get(topic)
    if event_id is None:
        event_id = _message_id(topic, message)
        entry.event_ids[topic] = event_id
    return event_id


def _cached_wire_payload(message: Any) -> str:
    """``json.dumps(message, default=str)`` computed once per message object.

    This is the exact serialization ``WebsocketGossipBackend`` puts on the
    wire; every peer backend publishes the same object, so the dumps runs
    once per publish instead of once per peer connection (#3874).
    """
    entry = _artifacts_for(message)
    return _artifact_text(entry, "wire", lambda: json.dumps(message, default=str))


def _cached_send_json_text(message: Any) -> str:
    """Text identical to ``starlette.WebSocket.send_json(message)``.

    ``send_json`` serializes on every call; gossip subscribers all receive
    the same message object, so the dumps is shared once per publish and
    each connection only pays the ASGI send (#3874). The parameters MUST
    match starlette's ``send_json`` exactly (``separators=(",", ":")``,
    ``ensure_ascii=False``, no ``default``) to preserve the wire format.
    """
    entry = _artifacts_for(message)
    return _artifact_text(entry, "rpc_text", lambda: json.dumps(message, separators=(",", ":"), ensure_ascii=False))


def _peer_name(url: str) -> str:
    """Short human-readable label for a peer URL (host[:port])."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.netloc or url


def _encode_message(message: Any) -> Any:
    """Serialize a message for transport, compressing when enabled."""

    if isinstance(message, str | bytes | bytearray):
        return message
    return encode_payload(message)


def _decode_message(message: Any) -> Any:
    """Decode a transport payload, transparently decompressing if needed."""

    if isinstance(message, str | bytes | bytearray):
        return decode_payload(message)
    return message


def _encode_batch(messages: list[Any]) -> str:
    """Serialize a list of messages as a single compressed batch frame.

    The list is JSON-serialized then compressed with the ``GZ:`` prefix, so
    receivers can transparently detect and decompress it.
    """

    return encode_payload(messages)


def _decode_batch(data: Any) -> list[Any]:
    """Decode a transport payload into a list of messages.

    Handles three cases transparently for backward compatibility:

    * Batched messages (a JSON array after decompression) -> returned as-is.
    * Single messages (a JSON object after decompression) -> wrapped in a list.
    * Raw strings/bytes (no ``GZ:`` prefix) -> decoded and wrapped in a list.
    """

    decoded = decode_payload(data) if isinstance(data, str | bytes | bytearray) else data
    if isinstance(decoded, list):
        return decoded
    return [decoded]
