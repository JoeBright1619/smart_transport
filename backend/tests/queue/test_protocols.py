"""Tests for the queue producer/consumer protocols and in-memory fakes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app.queue.consumer import MessageHandler, QueueConsumer
from app.queue.producer import QueueProducer
from app.schemas.gps import GPSPositionUpdate
from tests.queue.fakes import FakeQueueConsumer, FakeQueueProducer


def _valid_position() -> GPSPositionUpdate:
    return GPSPositionUpdate(
        vehicle_id="veh-123",
        tenant_id="tenant-1",
        lat=-1.9536,
        lng=30.0606,
        speed=45,
        heading=90,
        fuel=85,
        timestamp=datetime(2026, 9, 24, 9, 0, tzinfo=timezone.utc),
    )


class TestProtocolConformance:
    """The fakes must satisfy the runtime-checkable protocols so they can
    stand in for the real implementations in subscriber tests."""

    def test_fake_producer_satisfies_protocol(self):
        assert isinstance(FakeQueueProducer(), QueueProducer)

    def test_fake_consumer_satisfies_protocol(self):
        producer = FakeQueueProducer()
        assert isinstance(FakeQueueConsumer(producer), QueueConsumer)


class TestFakeQueue:
    """Round-trip behavior of the fake producer/consumer pair."""

    async def test_publish_then_consume(self):
        producer = FakeQueueProducer()
        consumer = FakeQueueConsumer(producer)
        received: list[dict] = []
        received_all = asyncio.Event()

        async def handler(body: dict) -> None:
            received.append(body)
            if len(received) >= 2:
                received_all.set()

        await producer.publish("positions", _valid_position())
        await producer.publish("positions", _valid_position())

        task = asyncio.create_task(consumer.consume("positions", handler))
        await asyncio.wait_for(received_all.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(received) == 2
        assert received[0]["vehicle_id"] == "veh-123"
        assert received[0]["lat"] == -1.9536

    async def test_publish_serializes_to_json(self):
        producer = FakeQueueProducer()
        await producer.publish("positions", _valid_position())
        raw = producer.queues["positions"].get_nowait()
        assert isinstance(raw, str)
        assert '"vehicle_id"' in raw
        assert '"vehicleId"' not in raw

    async def test_queues_are_independent(self):
        producer = FakeQueueProducer()
        await producer.publish("positions", _valid_position())
        assert producer.queues["positions"].qsize() == 1
        assert "occupancy" not in producer.queues

    async def test_handler_exception_propagates(self):
        producer = FakeQueueProducer()
        consumer = FakeQueueConsumer(producer)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await producer.publish("positions", _valid_position())
        with pytest.raises(RuntimeError, match="boom"):
            await consumer.consume("positions", bad_handler)


class TestHandlerTypeAlias:
    """``MessageHandler`` is exported so worker code can annotate its
    handler functions without importing ``Callable``/``Awaitable`` directly."""

    def test_handler_alias_is_usable(self):
        async def handler(body: dict) -> None:
            return None

        h: MessageHandler = handler
        assert callable(h)
