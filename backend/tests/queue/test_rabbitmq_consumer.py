"""Tests for RabbitMQConsumer. No broker; the connect factory is faked.

The fakes model the aio_pika shapes we touch:
- connection.channel() -> channel
- channel.set_qos(prefetch_count=...) (awaited, returns None)
- channel.declare_queue(name, durable=True) -> queue
- queue.iterator(timeout=...) -> async context manager yielding an
  async iterator of messages
- message.body (bytes), message.ack(), message.reject(requeue=...)
"""

from __future__ import annotations

import asyncio
import json
from typing import Any


from app.queue.rabbitmq import RabbitMQConsumer


class _FakeMessage:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.acked = False
        self.rejected: list[bool] = []  # list of requeue args

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, requeue: bool) -> None:
        self.rejected.append(requeue)


class _FakeIterator:
    """Yields a fixed list of messages then exits (cleanly)."""

    def __init__(self, messages: list[_FakeMessage]) -> None:
        self._messages = list(messages)

    def __aiter__(self) -> "_FakeIterator":
        return self

    async def __anext__(self) -> _FakeMessage:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def __aenter__(self) -> "_FakeIterator":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _FakeQueue:
    def __init__(self, messages: list[_FakeMessage]) -> None:
        self._messages = messages
        self.iterator_kwargs: dict[str, Any] = {}

    def iterator(self, **kwargs: Any) -> _FakeIterator:
        self.iterator_kwargs = kwargs
        return _FakeIterator(self._messages)


class _FakeChannel:
    def __init__(self, queue: _FakeQueue) -> None:
        self._queue = queue
        self.qos_prefetch: int | None = None
        self.declared: list[tuple[str, bool]] = []
        self.closed = False

    async def set_qos(self, prefetch_count: int) -> None:
        self.qos_prefetch = prefetch_count

    async def declare_queue(self, name: str, durable: bool = False) -> _FakeQueue:
        self.declared.append((name, durable))
        return self._queue

    async def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(self, channel: _FakeChannel) -> None:
        self._channel = channel
        self.closed = False

    async def channel(self) -> _FakeChannel:
        return self._channel

    async def close(self) -> None:
        self.closed = True


def _make_consumer(
    messages: list[_FakeMessage],
) -> tuple[RabbitMQConsumer, _FakeChannel, _FakeQueue, _FakeConnection]:
    queue = _FakeQueue(messages)
    channel = _FakeChannel(queue)
    connection = _FakeConnection(channel)

    async def factory() -> _FakeConnection:
        return connection

    consumer = RabbitMQConsumer("amqp://test", connect_factory=factory)
    return consumer, channel, queue, connection


class TestSetup:
    async def test_declares_durable_queue(self):
        consumer, channel, _, _ = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=asyncio.Event())
        assert channel.declared == [("positions", True)]

    async def test_sets_prefetch_count(self):
        consumer, channel, _, _ = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=asyncio.Event())
        assert channel.qos_prefetch == 1

    async def test_iterator_uses_bounded_timeout(self):
        """The iterator must not block forever — stop is checked per iteration."""
        consumer, _, queue, _ = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=asyncio.Event())
        assert queue.iterator_kwargs.get("timeout") == 1.0

    async def test_closes_channel_and_connection(self):
        consumer, channel, _, connection = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=asyncio.Event())
        assert channel.closed
        assert connection.closed


class TestHandling:
    async def test_handler_called_with_dict_body(self):
        msg = _FakeMessage(json.dumps({"vehicle_id": "veh-1"}).encode())
        consumer, _, _, _ = _make_consumer([msg])
        received: list[dict] = []

        async def handler(body: dict) -> None:
            received.append(body)

        await consumer.consume("positions", handler, stop=asyncio.Event())

        assert received == [{"vehicle_id": "veh-1"}]

    async def test_ack_on_success(self):
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, _, _ = _make_consumer([msg])
        await consumer.consume("positions", _noop_handler, stop=asyncio.Event())
        assert msg.acked is True
        assert msg.rejected == []

    async def test_nack_with_requeue_on_handler_exception(self):
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, _, _ = _make_consumer([msg])

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        # Suppress the logged traceback during the test.
        await consumer.consume("positions", bad_handler, stop=asyncio.Event())

        assert msg.acked is False
        assert msg.rejected == [True]  # requeue=True

    async def test_handler_exception_does_not_stop_loop(self):
        """A handler failure on one message must not abort consumption of
        subsequent messages in the same batch."""
        m1 = _FakeMessage(json.dumps({"n": 1}).encode())
        m2 = _FakeMessage(json.dumps({"n": 2}).encode())
        consumer, _, _, _ = _make_consumer([m1, m2])
        seen: list[int] = []

        async def handler(body: dict) -> None:
            seen.append(body["n"])
            if body["n"] == 1:
                raise RuntimeError("boom on 1")

        await consumer.consume("positions", handler, stop=asyncio.Event())

        assert seen == [1, 2]
        assert m1.rejected == [True]
        assert m2.acked is True


class TestStopBehaviour:
    async def test_stop_before_first_message_requeues_and_breaks(self):
        """If stop is already set when the consumer picks up a message,
        the message must be requeued (not ACKed) and the loop must exit."""
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, _, _ = _make_consumer([msg])
        stop = asyncio.Event()
        stop.set()

        await consumer.consume("positions", _noop_handler, stop=stop)

        assert msg.acked is False
        assert msg.rejected == [True]

    async def test_stop_during_batch_exits_after_requeue(self):
        """Messages processed before stop are ACKed; the first message seen
        after stop is requeued and the loop exits (later messages untouched)."""
        m1 = _FakeMessage(json.dumps({"n": 1}).encode())
        m2 = _FakeMessage(json.dumps({"n": 2}).encode())
        m3 = _FakeMessage(json.dumps({"n": 3}).encode())
        consumer, _, _, _ = _make_consumer([m1, m2, m3])
        stop = asyncio.Event()

        async def handler(body: dict) -> None:
            if body["n"] == 1:
                stop.set()  # ask for shutdown after the first message

        await consumer.consume("positions", handler, stop=stop)

        # m1 was processed and ACKed, m2 was seen with stop set -> requeued,
        # m3 was never touched.
        assert m1.acked is True
        assert m2.acked is False
        assert m2.rejected == [True]
        assert m3.acked is False
        assert m3.rejected == []


async def _noop_handler(_body: dict) -> None:
    return None
