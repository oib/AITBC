"""
Message Protocols Tests
Tests for message types and the task-message factory
"""

from datetime import UTC, datetime, timedelta

import pytest
from agent_app.protocols.communication import MessageType, Priority
from agent_app.protocols.message_types import TaskMessage, create_task_message


class TestMessageTypes:
    """Test message type creation and validation"""

    def test_task_message_creation(self):
        """Test creating a task message"""
        task_msg = TaskMessage(
            task_id="task_001", task_type="data_processing", task_data={"input": "test_data"}, priority=Priority.HIGH
        )

        assert task_msg.task_id == "task_001"
        assert task_msg.task_type == "data_processing"
        assert task_msg.priority == Priority.HIGH
        assert task_msg.status == "pending"

    def test_task_message_deadline_validation(self):
        """Test task message deadline validation"""
        past_deadline = datetime.now(UTC) - timedelta(hours=1)

        with pytest.raises(ValueError):
            TaskMessage(task_id="task_002", task_type="test", deadline=past_deadline)


class TestMessageFactoryFunctions:
    """Test message factory functions"""

    def test_create_task_message(self):
        """Test task message factory function"""
        message = create_task_message(
            sender_id="agent_001", receiver_id="agent_002", task_type="inference", task_data={"model": "gpt-4"}
        )

        assert message.sender_id == "agent_001"
        assert message.receiver_id == "agent_002"
        assert message.message_type == MessageType.TASK_ASSIGNMENT
        assert "task_id" in message.payload
        # #3447: payload is JSON-safe (model_dump mode="json"), not raw
        # enum/datetime objects.
        assert message.payload["priority"] == "normal"
        assert isinstance(message.payload["created_at"], str)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
