"""Tests for RabbitMQProducer. No real broker; the connect factory is faked."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import aio_pika
import pytest

from app.queue.rabbitmq import RabbitMQProducer
from app.schemas.gps import GPSPositionUpdate


class _FakeExchange:
    def __init__(self) -> None:
        self.published: list[Any] = []
        self.raise_once: Exception | None = None
        self.raise_always: Exception | None = None

    async def publish(self, message: Any, routing_key: str, **kwargs: Any) -> None:
        if self.raise_always is not None:
            raise self.raise_always
        if self.raise_once is not None:
            exc, self.raise_once = self.raise_once, None
            raise exc
        self.published.append(
            {"message": message, "routing_key": routing_key, **kwargs}
        )


class _FakeChannel:
    def __init__(self) -> None:
        self.declared: list[tuple[str, bool]] = []
        self.default_exchange = _FakeExchange()
        self.closed = False

    async def declare_queue(self, name: str, durable: bool = False) -> None:
        self.declared.append((name, durable))

    async def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(self) -> None:
        self.channels: list[_FakeChannel] = []
        self.closed = False

    async def channel(self) -> _FakeChannel:
        ch = _FakeChannel()
        self.channels.append(ch)
        return ch

    async def close(self) -> None:
        self.closed = True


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


def _producer_with(conn: _FakeConnection) -> tuple[RabbitMQProducer, list[int]]:
    calls: list[int] = []

    async def factory() -> _FakeConnection:
        calls.append(1)
        return conn

    return RabbitMQProducer("amqp://test", connect_factory=factory), calls


class TestConnectionLifecycle:
    async def test_publish_connects_lazily(self):
        conn = _FakeConnection()
        producer, calls = _producer_with(conn)
        assert calls == []

        await producer.publish("positions", _valid_position())
        assert len(calls) == 1
        assert producer._connection is conn

    async def test_second_publish_reuses_connection_and_queue(self):
        conn = _FakeConnection()
        producer, calls = _producer_with(conn)
        await producer.publish("positions", _valid_position())
        await producer.publish("positions", _valid_position())

        assert len(calls) == 1
        assert conn.channels[0].declared == [("positions", True)]

    async def test_publish_after_close_reconnects(self):
        conn = _FakeConnection()
        producer, calls = _producer_with(conn)
        await producer.publish("positions", _valid_position())
        await producer.close()
        await producer.publish("positions", _valid_position())
        assert len(calls) == 2

    async def test_close_is_idempotent(self):
        producer, _ = _producer_with(_FakeConnection())
        await producer.close()
        await producer.close()


class TestPublishBehaviour:
    async def test_body_is_json_snake_case(self):
        conn = _FakeConnection()
        producer, _ = _producer_with(conn)
        await producer.publish("positions", _valid_position())

        body = (
            conn.channels[0]
            .default_exchange.published[0]["message"]
            .body.decode("utf-8")
        )
        assert '"vehicle_id"' in body
        assert "vehicleId" not in body

    async def test_routing_key_matches_queue_name(self):
        conn = _FakeConnection()
        producer, _ = _producer_with(conn)
        await producer.publish("positions", _valid_position())
        assert (
            conn.channels[0].default_exchange.published[0]["routing_key"] == "positions"
        )

    async def test_publish_failure_propagates(self):
        conn = _FakeConnection()
        producer, _ = _producer_with(conn)
        await producer.publish("positions", _valid_position())
        conn.channels[
            0
        ].default_exchange.raise_always = aio_pika.exceptions.DeliveryError(
            None, "nacked"
        )
        with pytest.raises(aio_pika.exceptions.DeliveryError):
            await producer.publish("positions", _valid_position())

    async def test_connect_failure_propagates(self):
        async def factory() -> _FakeConnection:
            raise aio_pika.exceptions.AMQPConnectionError("broker down")

        producer = RabbitMQProducer("amqp://test", connect_factory=factory)
        with pytest.raises(aio_pika.exceptions.AMQPConnectionError):
            await producer.publish("positions", _valid_position())

    async def test_multiple_queues_declare_independently(self):
        conn = _FakeConnection()
        producer, _ = _producer_with(conn)
        await producer.publish("positions", _valid_position())
        await producer.publish("occupancy", _valid_position())
        declared = conn.channels[0].declared
        assert ("positions", True) in declared
        assert ("occupancy", True) in declared

    async def test_retries_once_on_channel_invalid_state(self):
        """A dropped connection invalidates the channel. ``publish`` must
        reconnect (fresh channel) and retry once, not surface the error to
        the caller — the message should land on the second attempt."""
        first = _FakeConnection()
        second = _FakeConnection()
        conns = iter([first, second])

        async def factory() -> _FakeConnection:
            return next(conns)

        producer = RabbitMQProducer("amqp://test", connect_factory=factory)
        # Open the first channel.
        await producer.publish("positions", _valid_position())
        # Next publish sees an invalid channel.
        first.channels[
            0
        ].default_exchange.raise_once = aio_pika.exceptions.ChannelInvalidStateError()

        await producer.publish("positions", _valid_position())

        # The retry used the *second* connection (fresh channel) and delivered.
        assert len(second.channels) == 1
        assert len(second.channels[0].default_exchange.published) == 1
        # The old channel was never told to raise again — the retry skipped it.
        assert first.channels[0].default_exchange.raise_once is None
