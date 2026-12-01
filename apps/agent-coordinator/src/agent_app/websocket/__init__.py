"""
WebSocket module for AITBC Agent Coordinator
"""

from .agent_stream import MESSAGES_STREAM, PRESENCE_STREAM, AgentStreamHandler, ConnectionManager, get_connection_manager

__all__ = [
    "AgentStreamHandler",
    "ConnectionManager",
    "MESSAGES_STREAM",
    "PRESENCE_STREAM",
    "get_connection_manager",
]
