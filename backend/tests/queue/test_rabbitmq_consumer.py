"""Tests for RabbitMQConsumer. No broker; the connect factory is faked.

The fakes model the aio_pika shapes we touch:
- connection.channel() -> channel
- channel.set_qos(prefetch_count=...) (awaited, returns None)
- channel.declare_queue(name, durable=True) -> queue
- channel.default_exchange.publish(message, routing_key=...) (captured)
- queue.get(timeout=...) -> message, or raises aio_pika.exceptions.QueueEmpty
- message.body (bytes), message.headers (dict), message.ack(),
  message.reject(requeue=...)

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
    def __init__(self, body: bytes, headers: dict | None = None) -> None:
        self.body = body
        self.headers = headers or {}
        self.acked = False
        self.rejected: list[bool] = []

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, requeue: bool) -> None:
        self.rejected.append(requeue)


class _FakeExchange:
    """Captures ``default_exchange.publish`` calls."""

    def __init__(self) -> None:
        self.published: list[dict] = []
        self.raise_on_publish: Exception | None = None

    async def publish(self, message, routing_key: str, **kwargs) -> None:
        if self.raise_on_publish is not None:
            raise self.raise_on_publish
        self.published.append(
            {
                "body": message.body,
                "headers": dict(message.headers or {}),
                "routing_key": routing_key,
            }
        )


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
        self.default_exchange = _FakeExchange()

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
    *,
    max_retries: int = 3,
) -> tuple[RabbitMQConsumer, _FakeChannel, _FakeQueue, _FakeConnection, asyncio.Event]:
    stop = asyncio.Event()
    queue = _FakeQueue(messages, stop_event=stop)
    channel = _FakeChannel(queue)
    connection = _FakeConnection(channel)

    async def factory() -> _FakeConnection:
        return connection

    consumer = RabbitMQConsumer(
        "amqp://test",
        connect_factory=factory,
        max_retries=max_retries,
    )
    return consumer, channel, queue, connection, stop


async def _noop_handler(_body: dict) -> None:
    return None


class TestSetup:
    async def test_declares_durable_queue(self):
        consumer, channel, _, _, stop = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert ("positions", True) in channel.declared
        assert ("positions.dlq", True) in channel.declared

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

    async def test_handler_exception_does_not_stop_loop(self):
        """A handler failure on one message must not abort consumption of
        subsequent messages in the same batch."""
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
        # First message failed -> re-published + ACKed original.
        assert m1.acked is True
        assert m1.rejected == []
        # Second message succeeded.
        assert m2.acked is True


class TestRetryPolicy:
    async def test_first_failure_republishes_with_incremented_header(self):
        """First handler failure: re-publish with x-retry-count=1, ACK
        the original (not reject)."""
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=3)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        assert msg.acked is True
        assert msg.rejected == []
        assert len(channel.default_exchange.published) == 1
        published = channel.default_exchange.published[0]
        assert published["routing_key"] == "positions"
        assert published["body"] == msg.body
        assert published["headers"]["x-retry-count"] == 1

    async def test_second_failure_increments_again(self):
        """A message already carrying x-retry-count=1 gets re-published
        with x-retry-count=2 on the next failure."""
        msg = _FakeMessage(
            json.dumps({"x": 1}).encode(),
            headers={"x-retry-count": 1},
        )
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=3)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        assert msg.acked is True
        assert msg.rejected == []
        assert channel.default_exchange.published[0]["headers"]["x-retry-count"] == 2

    async def test_max_retries_exceeded_routes_to_dlq(self):
        """At x-retry-count == max_retries, the message is published to
        {queue}.dlq and the original is ACKed (not rejected)."""
        import json

        from app.queue.messages import DLQEnvelope

        msg = _FakeMessage(
            json.dumps({"x": 1}).encode(),
            headers={"x-retry-count": 3},
        )
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=3)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        # Original ACKed, not rejected.
        assert msg.acked is True
        assert msg.rejected == []

        # One publish, to positions.dlq, envelope-shaped.
        assert len(channel.default_exchange.published) == 1
        published = channel.default_exchange.published[0]
        assert published["routing_key"] == "positions.dlq"
        envelope = DLQEnvelope.model_validate_json(published["body"])
        assert envelope.original == {"x": 1}
        assert envelope.error_type == "RuntimeError"
        assert envelope.error_message == "boom"
        assert envelope.attempts == 3
        assert envelope.queue == "positions"

    async def test_max_retries_custom_value(self):
        """A custom max_retries is honored — the same header value that
        drops at max_retries=3 re-publishes at max_retries=5."""
        msg = _FakeMessage(
            json.dumps({"x": 1}).encode(),
            headers={"x-retry-count": 3},
        )
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=5)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        assert msg.acked is True
        assert msg.rejected == []
        assert channel.default_exchange.published[0]["headers"]["x-retry-count"] == 4

    async def test_republish_failure_does_not_ack(self):
        """If the re-publish raises, the original is NOT ACKed — the
        broker redelivers it on the next connection (at-least-once)."""
        msg = _FakeMessage(json.dumps({"x": 1}).encode())
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=3)
        channel.default_exchange.raise_on_publish = RuntimeError("publish failed")

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        try:
            await consumer.consume("positions", bad_handler, stop=stop)
        except RuntimeError as exc:
            assert "publish failed" in str(exc)
        else:
            raise AssertionError("consume should have propagated the publish failure")

        assert msg.acked is False  # NOT acked -> broker will redeliver
        assert msg.rejected == []  # NOT rejected either

    async def test_existing_headers_preserved_on_republish(self):
        """Non-retry headers (e.g. tracing metadata) survive the round-trip."""
        msg = _FakeMessage(
            json.dumps({"x": 1}).encode(),
            headers={"x-retry-count": 0, "x-trace-id": "abc-123"},
        )
        consumer, channel, _, _, stop = _make_consumer([msg], max_retries=3)

        async def bad_handler(_body: dict) -> None:
            raise RuntimeError("boom")

        await consumer.consume("positions", bad_handler, stop=stop)

        published_headers = channel.default_exchange.published[0]["headers"]
        assert published_headers["x-retry-count"] == 1
        assert published_headers["x-trace-id"] == "abc-123"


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


class TestRouteToDLQ:
    async def test_route_publishes_envelope_and_acks_original(self):
        """_route_to_dlq publishes the DLQEnvelope to {queue}.dlq and
        ACKs the original."""
        import json

        from app.queue.messages import DLQEnvelope

        # Build a message that's already at max retries.
        original_body = json.dumps({"vehicle_id": "veh-1", "speed": 30}).encode()
        msg = _FakeMessage(original_body, headers={"x-retry-count": 3})
        consumer, channel, _, _, _ = _make_consumer([], max_retries=3)

        # Call _route_to_dlq directly (the consumer's channel is opened
        # by consume; we need to prime it).
        # Easier: drive through consume by having the handler raise 4 times?
        # No — _route_to_dlq is what we're testing. Prime the channel:
        consumer._connection = await consumer._connect_factory()
        consumer._channel = await consumer._connection.channel()

        await consumer._route_to_dlq(msg, "positions", RuntimeError("db down"))

        # Original ACKed (not rejected).
        assert msg.acked is True
        assert msg.rejected == []

        # Exactly one publish, to positions.dlq.
        assert len(channel.default_exchange.published) == 1
        published = channel.default_exchange.published[0]
        assert published["routing_key"] == "positions.dlq"
        assert published["headers"]["x-retry-count"] == 3

        # The body parses as a DLQEnvelope with the right fields.
        envelope = DLQEnvelope.model_validate_json(published["body"])
        assert envelope.original == {"vehicle_id": "veh-1", "speed": 30}
        assert envelope.error_type == "RuntimeError"
        assert envelope.error_message == "db down"
        assert envelope.attempts == 3
        assert envelope.queue == "positions"
        assert envelope.failed_at.tzinfo is not None

    async def test_dlq_publish_failure_does_not_ack(self):
        """If the DLQ publish raises, the original is NOT ACKed — the
        broker redelivers it (at-least-once)."""
        import json
        import pytest

        msg = _FakeMessage(json.dumps({"x": 1}).encode(), headers={"x-retry-count": 3})
        consumer, channel, _, _, _ = _make_consumer([], max_retries=3)
        consumer._connection = await consumer._connect_factory()
        consumer._channel = await consumer._connection.channel()
        channel.default_exchange.raise_on_publish = RuntimeError("dlq down")

        with pytest.raises(RuntimeError, match="dlq down"):
            await consumer._route_to_dlq(msg, "positions", RuntimeError("boom"))

        assert msg.acked is False
        assert msg.rejected == []

    async def test_route_uses_max_retries_for_attempts(self):
        """attempts in the envelope == max(retry_count, 1)."""
        import json

        from app.queue.messages import DLQEnvelope

        msg = _FakeMessage(
            json.dumps({"x": 1}).encode(),
            headers={"x-retry-count": 5},  # higher than max_retries
        )
        consumer, channel, _, _, _ = _make_consumer([], max_retries=3)
        consumer._connection = await consumer._connect_factory()
        consumer._channel = await consumer._connection.channel()

        await consumer._route_to_dlq(msg, "positions", RuntimeError("boom"))

        published = channel.default_exchange.published[0]
        envelope = DLQEnvelope.model_validate_json(published["body"])
        assert envelope.attempts == 5  # max(5, 1) = 5

    async def test_route_handles_missing_retry_header(self):
        """A message with no x-retry-count header gets attempts=1 (not 0)."""
        import json

        from app.queue.messages import DLQEnvelope

        msg = _FakeMessage(json.dumps({"x": 1}).encode())  # no headers
        consumer, channel, _, _, _ = _make_consumer([], max_retries=3)
        consumer._connection = await consumer._connect_factory()
        consumer._channel = await consumer._connection.channel()

        await consumer._route_to_dlq(msg, "positions", RuntimeError("boom"))

        published = channel.default_exchange.published[0]
        envelope = DLQEnvelope.model_validate_json(published["body"])
        assert envelope.attempts == 1

    async def test_consume_declares_dlq_alongside_queue(self):
        """consume declares {queue_name}.dlq alongside {queue_name}."""
        consumer, channel, _, _, stop = _make_consumer([])
        await consumer.consume("positions", _noop_handler, stop=stop)
        assert ("positions", True) in channel.declared
        assert ("positions.dlq", True) in channel.declared
