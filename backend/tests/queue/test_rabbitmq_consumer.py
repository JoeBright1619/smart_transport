"""Tests for RabbitMQConsumer. No broker; the connect factory is faked.

The fakes model the aio_pika shapes we touch:
- connection.channel() -> channel
- channel.set_qos(prefetch_count=...) (awaited, returns None)
- channel.declare_queue(name, durable=True) -> queue
- queue.get(timeout=...) -> message, or raises aio_pika.exceptions.QueueEmpty
- message.body (bytes), message.ack(), message.reject(requeue=...)

The fake queue signals "exhausted" by setting a stop event, so unit tests
terminate. A real queue blocks forever (until timeout) when empty; the
consumer's loop is written for that behavior, and the tests work around it
by pre-setting or auto-setting ``stop``.
"""

from __future__ import annotations

import asyncio
import json

import aio_pika

from app.queue.rabbitmq import RabbitMQConsumer


class _FakeMessage:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.acked = False
        self.rejected: list[bool] = []

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, requeue: bool) -> None:
        self.rejected.append(requeue)


class _FakeQueue:
    """Models ``queue.get(timeout=...)``: returns messages, then raises
    ``QueueEmpty`` on exhaustion. On exhaustion, sets ``stop_event`` (if
    provided) so a unit test consuming a finite batch terminates.
    ``message_count`` tracks remaining messages, matching RabbitMQ's
    ``declaration_result.message_count``."""

    def __init__(
        self,
        messages: list[_FakeMessage],
        stop_event: asyncio.Event | None = None,
    ) -> None:
        self._messages = list(messages)
        self.message_count = len(messages)
        self._stop_event = stop_event

    async def get(self, timeout: float | None = None) -> _FakeMessage:
        if not self._messages:
            if self._stop_event is not None:
                self._stop_event.set()
            raise aio_pika.exceptions.QueueEmpty()
        self.message_count -= 1
        return self._messages.pop(0)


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
) -> tuple[RabbitMQConsumer, _FakeChannel, _FakeQueue, _FakeConnection, asyncio.Event]:
    stop = asyncio.Event()
    queue = _FakeQueue(messages, stop_event=stop)
    channel = _FakeChannel(queue)
    connection = _FakeConnection(channel)

    async def factory() -> _FakeConnection:
        return connection

    consumer = RabbitMQConsumer("amqp://test", connect_factory=factory)
    return consumer, channel, queue, connection, stop


async def _noop_handler(_body: dict) -> None:
    return None


class TestSetup:
    async def test_declares_durable_queue(self):
        consumer, channel, _, _, stop = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert channel.declared == [("positions", True)]

    async def test_sets_prefetch_count(self):
        consumer, channel, _, _, stop = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert channel.qos_prefetch == 1

    async def test_closes_channel_and_connection(self):
        consumer, channel, _, connection, stop = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert channel.closed
        assert connection.closed


class TestHandling:
    async def test_handler_called_with_dict_body(self):
        msg = _FakeMessage(json.dumps({"vehicle_id": "veh-1"}).encode())
        consumer, _, _, _, stop = _make_consumer([msg])
        received: list[dict] = []

        async def handler(body: dict) -> None:
            received.append(body)

        await consumer.consume("positions", handler, stop=stop)

        assert received == [{"vehicle_id": "veh-1"}]

    async def test_ack_on_success(self):
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, _, _, stop = _make_consumer([msg])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert msg.acked is True
        assert msg.rejected == []

    async def test_nack_with_requeue_on_handler_exception(self):
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, _, _, stop = _make_consumer([msg])

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        assert msg.acked is False
        assert msg.rejected == [True]

    async def test_handler_exception_does_not_stop_loop(self):
        m1 = _FakeMessage(json.dumps({"n": 1}).encode())
        m2 = _FakeMessage(json.dumps({"n": 2}).encode())
        consumer, _, _, _, stop = _make_consumer([m1, m2])
        seen: list[int] = []

        async def handler(body: dict) -> None:
            seen.append(body["n"])
            if body["n"] == 1:
                raise RuntimeError("boom on 1")

        await consumer.consume("positions", handler, stop=stop)

        assert seen == [1, 2]
        assert m1.rejected == [True]
        assert m2.acked is True


class TestStopBehaviour:
    async def test_stop_before_consume_processes_nothing(self):
        """If ``stop`` is already set when ``consume`` is called, the loop
        body never runs — the message stays in the queue, unACKed."""
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, _, queue, _, _auto_stop = _make_consumer([msg])
        caller_stop = asyncio.Event()
        caller_stop.set()

        await consumer.consume("positions", _noop_handler, stop=caller_stop)

        assert msg.acked is False
        assert msg.rejected == []
        assert queue.message_count == 1  # still in the queue

    async def test_stop_during_batch_exits_before_next_get(self):
        """Handler sets ``stop`` after the first message; the loop checks
        ``stop`` before the next ``get()`` and exits — later messages remain
        in the queue, unprocessed."""
        m1 = _FakeMessage(json.dumps({"n": 1}).encode())
        m2 = _FakeMessage(json.dumps({"n": 2}).encode())
        m3 = _FakeMessage(json.dumps({"n": 3}).encode())
        consumer, _, queue, _, _auto_stop = _make_consumer([m1, m2, m3])
        caller_stop = asyncio.Event()

        async def handler(body: dict) -> None:
            if body["n"] == 1:
                caller_stop.set()

        await consumer.consume("positions", handler, stop=caller_stop)

        assert m1.acked is True
        assert m2.acked is False
        assert m2.rejected == []
        assert m3.acked is False
        assert m3.rejected == []
        assert queue.message_count == 2  # m2, m3 remain
