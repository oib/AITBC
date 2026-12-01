"""
Tests for Agent Communication Protocols
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from agent_app.protocols.communication import (
    AgentMessage,
    BroadcastProtocol,
    CommunicationManager,
    CommunicationProtocol,
    MessageType,
    Priority,
)


class TestAgentMessage:
    """Test AgentMessage class"""

    def test_message_creation(self):
        """Test message creation"""
        message = AgentMessage(
            sender_id="agent-001",
            receiver_id="agent-002",
            message_type=MessageType.DIRECT,
            priority=Priority.NORMAL,
            payload={"data": "test"},
        )

        assert message.sender_id == "agent-001"
        assert message.receiver_id == "agent-002"
        assert message.message_type == MessageType.DIRECT
        assert message.priority == Priority.NORMAL
        assert message.payload["data"] == "test"
        assert message.ttl == 300

    def test_message_serialization(self):
        """Test message serialization"""
        message = AgentMessage(
            sender_id="agent-001",
            receiver_id="agent-002",
            message_type=MessageType.DIRECT,
            priority=Priority.NORMAL,
            payload={"data": "test"},
        )

        # To dict
        message_dict = message.to_dict()
        assert message_dict["sender_id"] == "agent-001"
        assert message_dict["message_type"] == "direct"
        assert message_dict["priority"] == "normal"

        # From dict
        restored_message = AgentMessage.from_dict(message_dict)
        assert restored_message.sender_id == message.sender_id
        assert restored_message.receiver_id == message.receiver_id
        assert restored_message.message_type == message.message_type
        assert restored_message.priority == message.priority

    def test_message_expiration(self):
        """Test message expiration"""
        old_message = AgentMessage(
            sender_id="agent-001",
            receiver_id="agent-002",
            message_type=MessageType.DIRECT,
            timestamp=datetime.now(UTC) - timedelta(seconds=400),
            ttl=300,
        )

        # Message should be expired
        age = (datetime.now(UTC) - old_message.timestamp).total_seconds()
        assert age > old_message.ttl


class TestBroadcastProtocol:
    """Test BroadcastProtocol class"""

    @pytest.fixture
    def broadcast_protocol(self):
        """Create broadcast protocol"""
        return BroadcastProtocol("agent-001", "test-channel")

    def test_subscribe_unsubscribe(self, broadcast_protocol):
        """Test subscribe and unsubscribe"""
        broadcast_protocol.subscribe("agent-002")
        assert "agent-002" in broadcast_protocol.subscribers

        broadcast_protocol.unsubscribe("agent-002")
        assert "agent-002" not in broadcast_protocol.subscribers

    def test_broadcast(self, broadcast_protocol):
        """Test broadcasting"""
        broadcast_protocol.subscribe("agent-002")
        broadcast_protocol.subscribe("agent-003")

        message = AgentMessage(
            sender_id="agent-001",
            message_type=MessageType.DISCOVERY,
            priority=Priority.NORMAL,
            payload={"agent_id": "agent-001"},
        )

        # Mock the send_message method
        broadcast_protocol.send_message = AsyncMock(return_value=True)

        asyncio.run(broadcast_protocol.broadcast(message))

        # Should send to 2 subscribers (not including self)
        assert broadcast_protocol.send_message.call_count == 2


class TestCommunicationManager:
    """Test CommunicationManager class"""

    @pytest.fixture
    def comm_manager(self):
        """Create communication manager"""
        return CommunicationManager("agent-001")

    def test_add_protocol(self, comm_manager):
        """Test adding protocol"""
        protocol = Mock(spec=CommunicationProtocol)
        comm_manager.add_protocol("test", protocol)

        assert "test" in comm_manager.protocols
        assert comm_manager.protocols["test"] == protocol

    def test_get_protocol(self, comm_manager):
        """Test getting protocol"""
        protocol = Mock(spec=CommunicationProtocol)
        comm_manager.add_protocol("test", protocol)

        retrieved_protocol = comm_manager.get_protocol("test")
        assert retrieved_protocol == protocol

        # Test non-existent protocol
        assert comm_manager.get_protocol("non-existent") is None

    @pytest.mark.asyncio
    async def test_send_message(self, comm_manager):
        """Test sending message"""
        protocol = Mock(spec=CommunicationProtocol)
        protocol.send_message = AsyncMock(return_value=True)
        comm_manager.add_protocol("test", protocol)

        message = AgentMessage(
            sender_id="agent-001",
            message_type=MessageType.HEARTBEAT,
            priority=Priority.LOW,
            payload={"timestamp": datetime.now(UTC).isoformat()},
        )
        result = await comm_manager.send_message("test", message)

        assert result is True
        protocol.send_message.assert_called_once_with(message)

    @pytest.mark.asyncio
    async def test_register_handler(self, comm_manager):
        """Test registering handler"""
        protocol = Mock(spec=CommunicationProtocol)
        protocol.register_handler = Mock()
        comm_manager.add_protocol("test", protocol)

        handler = AsyncMock()
        comm_manager.register_handler("test", MessageType.HEARTBEAT, handler)

        protocol.register_handler.assert_called_once_with(MessageType.HEARTBEAT, handler)


# Integration tests
class TestCommunicationIntegration:
    """Integration tests for communication system"""

    @pytest.mark.asyncio
    async def test_message_flow(self):
        """Test complete message flow"""
        # Create communication manager
        comm_manager = CommunicationManager("agent-001")

        # Create protocol
        broadcast = BroadcastProtocol("agent-001")
        comm_manager.add_protocol("broadcast", broadcast)

        # Mock message sending
        broadcast.send_message = AsyncMock(return_value=True)

        # Register handler
        async def handle_heartbeat(message):
            assert message.sender_id == "agent-002"
            assert message.message_type == MessageType.HEARTBEAT

        comm_manager.register_handler("broadcast", MessageType.HEARTBEAT, handle_heartbeat)

        # Send heartbeat
        heartbeat = AgentMessage(
            sender_id="agent-001",
            message_type=MessageType.HEARTBEAT,
            priority=Priority.LOW,
            payload={"timestamp": datetime.now(UTC).isoformat()},
        )
        result = await comm_manager.send_message("broadcast", heartbeat)

        assert result is True
        broadcast.send_message.assert_called_once()


if __name__ == "__main__":
    pytest.main([__file__])
