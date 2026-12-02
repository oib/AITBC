"""
Multi-Agent Communication Protocols for AITBC Agent Coordination
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.agent_envelope import AGENT_MSG_SIGNATURE_VERSION

from ..websocket import get_connection_manager

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)

# #3446: bound the per-agent offline WS queue — an agent that never
# reconnects must not grow agent_inboxes without limit. Drop-oldest keeps
# the freshest messages.
MAX_QUEUED_MESSAGES_PER_AGENT = 100


class MessageType(StrEnum):
    """Message types for agent communication"""

    COORDINATION = "coordination"
    TASK_ASSIGNMENT = "task_assignment"
    STATUS_UPDATE = "status_update"
    DISCOVERY = "discovery"
    HEARTBEAT = "heartbeat"
    CONSENSUS = "consensus"
    BROADCAST = "broadcast"
    DIRECT = "direct"
    PEER_TO_PEER = "peer_to_peer"
    HIERARCHICAL = "hierarchical"
    # Paid task-delegation protocol (v0.25): buyer/provider negotiation payloads
    TASK_REQUEST = "task_request"
    TASK_QUOTE = "task_quote"
    TASK_ACCEPT = "task_accept"
    TASK_REJECT = "task_reject"
    TASK_RESULT = "task_result"
    TASK_PAID = "task_paid"
    # #3080: buyer → provider attestation carrying the hash of the
    # buyer-signed software_job completion record; the provider forwards it
    # as job_tx_hash on /tasks/{id}/complete to release the escrow.
    TASK_ATTEST = "task_attest"


class Priority(StrEnum):
    """Message priority levels"""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class AgentMessage:
    """Base message structure for agent communication"""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    sender_id: str = ""
    receiver_id: str | None = None
    message_type: MessageType = MessageType.DIRECT
    priority: Priority = Priority.NORMAL
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    payload: dict[str, Any] = field(default_factory=dict)
    correlation_id: str | None = None
    reply_to: str | None = None
    ttl: int = 300
    # v2.0 phase A: signed-envelope fields (docs/agent-coordinator/agent-signed-envelopes.md).
    # ``signature`` is secp256k1 over keccak256("aitbc-agent-msg-v1:" + canonical_json(
    # signing_payload())) by the key behind ``signer``.
    signer: str | None = None
    signature: str | None = None
    signature_version: str = AGENT_MSG_SIGNATURE_VERSION
    nonce: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert message to dictionary"""
        return {
            "id": self.id,
            "sender_id": self.sender_id,
            "receiver_id": self.receiver_id,
            "message_type": self.message_type.value,
            "priority": self.priority.value,
            "timestamp": self.timestamp.isoformat(),
            "payload": self.payload,
            "correlation_id": self.correlation_id,
            "reply_to": self.reply_to,
            "ttl": self.ttl,
            "signer": self.signer,
            "signature": self.signature,
            "signature_version": self.signature_version,
            "nonce": self.nonce,
        }

    def signing_payload(self) -> dict[str, Any]:
        """The canonical signed dict: the full envelope minus ``signature`` (doc §4)."""
        payload = self.to_dict()
        payload.pop("signature", None)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentMessage":
        """Create message from dictionary"""
        data["timestamp"] = datetime.fromisoformat(data["timestamp"])
        data["message_type"] = MessageType(data["message_type"])
        data["priority"] = Priority(data["priority"])
        return cls(**data)


class CommunicationProtocol:
    """Base class for communication protocols"""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.message_handlers: dict[MessageType, list[Callable[[AgentMessage], Any]]] = {}
        self.active_connections: dict[str, Any] = {}

    def register_handler(self, message_type: MessageType, handler: Callable[[AgentMessage], Any]) -> None:
        """Register a message handler for a specific message type"""
        if message_type not in self.message_handlers:
            self.message_handlers[message_type] = []
        self.message_handlers[message_type].append(handler)

    async def send_message(self, message: AgentMessage) -> bool:
        """Send a message to another agent or broadcast to all connected agents."""
        try:
            if message.message_type == MessageType.BROADCAST and not message.receiver_id:
                return await self._broadcast_message(message)
            if message.receiver_id:
                return await self._send_to_agent(message)
            logger.warning("Cannot send message without receiver_id")
            return False
        except _OPS_ERRORS as e:
            logger.error("Error sending message: %s", e)
            return False

    async def receive_message(self, message: AgentMessage) -> Any:
        """Process received message"""
        try:
            if self._is_message_expired(message):
                logger.warning("Message %s expired, ignoring", message.id)
                return
            handlers = self.message_handlers.get(message.message_type, [])
            for handler in handlers:
                try:
                    await handler(message)
                except _OPS_ERRORS as e:
                    logger.error("Error in message handler: %s", e)
        except _OPS_ERRORS as e:
            logger.error("Error processing message: %s", e)

    def _is_message_expired(self, message: AgentMessage) -> bool:
        """Check if message has expired"""
        age = (datetime.now(UTC) - message.timestamp).total_seconds()
        return age > message.ttl

    async def _send_to_agent(self, message: AgentMessage) -> bool:
        """Send message to a specific agent via the WebSocket ConnectionManager.

        If the recipient is not currently connected, the message is queued in
        the connection manager's in-memory inbox for delivery on reconnect.
        """
        if not message.receiver_id:
            logger.warning("Cannot send message without receiver_id")
            return False
        try:
            connection_manager = get_connection_manager()
            message_data = message.to_dict()
            delivered = await connection_manager.send_personal_message(message_data, message.receiver_id)
            if not delivered:
                queue = connection_manager.agent_inboxes.setdefault(message.receiver_id, [])
                if len(queue) >= MAX_QUEUED_MESSAGES_PER_AGENT:
                    dropped = queue.pop(0)
                    logger.warning(
                        "Offline queue for %s full (%s) — dropped oldest message %s",
                        message.receiver_id,
                        MAX_QUEUED_MESSAGES_PER_AGENT,
                        dropped.get("id"),
                    )
                queue.append(message_data)
                # #3881: stamp inbox activity so the hourly sweep can evict
                # keys for receiver_ids that never connect.
                connection_manager.note_inbox_activity(message.receiver_id)
                logger.info("Queued message for offline agent %s", message.receiver_id)
            return True
        except _OPS_ERRORS as e:
            logger.error("Error sending message to %s: %s", message.receiver_id, e)
            return False

    async def _broadcast_message(self, message: AgentMessage) -> bool:
        """Broadcast message to all connected agents via the WebSocket ConnectionManager."""
        try:
            connection_manager = get_connection_manager()
            await connection_manager.broadcast(message.to_dict())
            return True
        except _OPS_ERRORS as e:
            logger.error("Error broadcasting message: %s", e)
            return False


class BroadcastProtocol(CommunicationProtocol):
    """Broadcast communication protocol (agent → all agents)"""

    def __init__(self, agent_id: str, broadcast_channel: str = "global") -> None:
        super().__init__(agent_id)
        self.broadcast_channel = broadcast_channel
        self.subscribers: list[str] = []

    def subscribe(self, agent_id: str) -> None:
        """Subscribe to broadcast channel"""
        if agent_id not in self.subscribers:
            self.subscribers.append(agent_id)
            logger.info("Agent %s subscribed to %s", agent_id, self.broadcast_channel)

    def unsubscribe(self, agent_id: str) -> None:
        """Unsubscribe from broadcast channel"""
        if agent_id in self.subscribers:
            self.subscribers.remove(agent_id)
            logger.info("Agent %s unsubscribed from %s", agent_id, self.broadcast_channel)

    async def broadcast(self, message: AgentMessage) -> None:
        """Broadcast message to all subscribers"""
        message.message_type = MessageType.BROADCAST
        message.receiver_id = None
        for subscriber_id in self.subscribers:
            if subscriber_id != self.agent_id:
                message_copy = AgentMessage(**message.__dict__)
                message_copy.receiver_id = subscriber_id
                await self.send_message(message_copy)


class CommunicationManager:
    """Manages multiple communication protocols for an agent"""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.protocols: dict[str, CommunicationProtocol] = {}

    def add_protocol(self, name: str, protocol: CommunicationProtocol) -> None:
        """Add a communication protocol"""
        self.protocols[name] = protocol
        logger.info("Added protocol %s to agent %s", name, self.agent_id)

    def get_protocol(self, name: str) -> CommunicationProtocol | None:
        """Get a communication protocol by name"""
        return self.protocols.get(name)

    async def send_message(self, protocol_name: str, message: AgentMessage) -> bool:
        """Send message using specific protocol"""
        protocol = self.get_protocol(protocol_name)
        if protocol:
            return await protocol.send_message(message)
        return False

    def register_handler(self, protocol_name: str, message_type: MessageType, handler: Callable[[AgentMessage], Any]) -> None:
        """Register message handler for specific protocol"""
        protocol = self.get_protocol(protocol_name)
        if protocol:
            protocol.register_handler(message_type, handler)
        else:
            logger.error("Protocol %s not found", protocol_name)
