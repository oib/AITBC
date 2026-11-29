"""#3470: task delivery must be deadline-bound, size-capped, and run on
bounded workers off the single serial distribution loop; priority queues
are bounded and reject (not silently drop) when full."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import agent_app.routing.load_balancer as lb_module
from agent_app.protocols.message_types import create_task_message
from agent_app.routing.load_balancer import LoadBalancer, TaskDistributor, TaskPriority


def make_distributor(**kwargs: Any) -> TaskDistributor:
    return TaskDistributor(LoadBalancer(registry=AsyncMock()), **kwargs)


def task_message() -> Any:
    return create_task_message(
        sender_id="task_distributor",
        receiver_id="agent-1",
        task_type="x",
        task_data={"task_id": "t-3470"},
        task_id="t-3470",
    )


async def test_priority_queue_is_bounded_and_rejects() -> None:
    td = make_distributor(queue_max_depth=2)
    assert await td.submit_task({"n": 1}, TaskPriority.NORMAL) is True
    assert await td.submit_task({"n": 2}, TaskPriority.NORMAL) is True
    assert await td.submit_task({"n": 3}, TaskPriority.NORMAL) is False
    assert td.priority_queues[TaskPriority.NORMAL].qsize() == 2
    assert td.distribution_stats["tasks_rejected_queue_full"] == 1
    # Other priorities are unaffected.
    assert await td.submit_task({"n": 4}, TaskPriority.HIGH) is True


async def test_delivery_runs_on_bounded_workers_not_serial_loop() -> None:
    td = make_distributor(delivery_concurrency=1)
    gate = asyncio.Event()
    started: list[str] = []

    async def spy(task_info: dict) -> None:
        started.append(task_info["task_data"]["tag"])
        await gate.wait()

    td._distribute_task = spy  # type: ignore[method-assign]
    loop = asyncio.create_task(td.start_distribution())
    try:
        await td.submit_task({"tag": "first"}, TaskPriority.NORMAL)
        await td.submit_task({"tag": "second"}, TaskPriority.NORMAL)
        for _ in range(100):
            if started:
                break
            await asyncio.sleep(0.01)
        assert started == ["first"]
        # The single slot is held by the blocked first task — the second
        # stays queued rather than running concurrently.
        await asyncio.sleep(0.05)
        assert started == ["first"]
        gate.set()
        for _ in range(100):
            if len(started) == 2:
                break
            await asyncio.sleep(0.01)
        assert started == ["first", "second"]
    finally:
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop


# --- Loopback HTTP fixtures for the delivery deadline/size-cap pins ---------


async def _drain_request(reader: asyncio.StreamReader) -> None:
    """Consume request head + body so the handler can respond cleanly."""
    data = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in data.decode("latin-1").split("\r\n"):
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    if length:
        await reader.readexactly(length)


async def _agent_hung(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await _drain_request(reader)
        await asyncio.sleep(30)  # never responds — client deadline must fire
    finally:
        writer.close()


async def _agent_flood(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await _drain_request(reader)
        body = b"x" * 4096
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
        writer.write(f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
        writer.write(body)
        await writer.drain()
    finally:
        writer.close()


async def _agent_ok(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await _drain_request(reader)
        body = b'{"accepted": true}'
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
        writer.write(f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
        writer.write(body)
        await writer.drain()
    finally:
        writer.close()


async def _serve(handler: Any) -> tuple[asyncio.AbstractServer, int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _distributor_for(port: int, monkeypatch: pytest.MonkeyPatch) -> TaskDistributor:
    monkeypatch.setattr(lb_module, "avalidate_fleet_outbound_url", AsyncMock())
    lb = LoadBalancer(registry=AsyncMock())
    lb.registry.get_agent_by_id = lambda agent_id: SimpleNamespace(  # noqa: E731
        endpoints={"http": f"http://127.0.0.1:{port}"}
    )
    return TaskDistributor(
        lb,
        delivery_timeout=0.3,
        delivery_max_response_bytes=1024,
        delivery_concurrency=4,
        queue_max_depth=8,
    )


async def _deliver(td: TaskDistributor) -> tuple[bool, float]:
    start = time.monotonic()
    result = await td._send_task_to_agent("agent-x", task_message())
    return result, time.monotonic() - start


async def test_delivery_total_deadline_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = await _serve(_agent_hung)
    try:
        result, elapsed = await _deliver(_distributor_for(port, monkeypatch))
        assert result is False
        # Total deadline fired — far under the old per-read-5s shape.
        assert elapsed < 5.0
    finally:
        server.close()
        await server.wait_closed()


async def test_delivery_response_aborted_at_byte_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = await _serve(_agent_flood)
    try:
        result, elapsed = await _deliver(_distributor_for(port, monkeypatch))
        assert result is False
        # Aborted at the byte cap without buffering the whole body.
        assert elapsed < 5.0
    finally:
        server.close()
        await server.wait_closed()


async def test_delivery_small_2xx_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = await _serve(_agent_ok)
    try:
        result, _ = await _deliver(_distributor_for(port, monkeypatch))
        assert result is True
    finally:
        server.close()
        await server.wait_closed()
