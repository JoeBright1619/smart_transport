"""Integration test for the full queue layer.

Publishes 10 messages through ``RabbitMQProducer`` and consumes them with
``RabbitMQConsumer``, asserting:
  - Every message arrives with its payload intact (round-trip through
    ``PositionMessage`` loses no fields).
  - The queue is empty after consumption — equivalent to "all 10 ACKed,"
    because a NACKed-with-requeue message would remain in the queue.

Marked ``integration`` — skipped unless ``-m integration`` is passed, and
skipped (not errored) if the broker is unreachable.

Requires RabbitMQ running (``docker compose up -d rabbitmq``).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone

import aio_pika
import pytest

from app.core.config import settings
from app.queue.messages import PositionMessage
from app.queue.rabbitmq import RabbitMQConsumer, RabbitMQProducer
from app.schemas.gps import GPSPositionUpdate

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def broker_ready() -> str:
    """Skip the test if the broker is not reachable at ``settings.RABBITMQ_URL``.

    Returns the URL so the test can build producer/consumer against it.
    """
    url = settings.RABBITMQ_URL
    try:
        connection = await asyncio.wait_for(aio_pika.connect_robust(url), timeout=3.0)
    except (
        Exception
    ) as exc:  # aio_pika.exceptions.AMQPConnectionError, TimeoutError, ...
        pytest.skip(f"RabbitMQ not reachable at {url}: {exc}")
    await connection.close()
    return url


@pytest.fixture
async def unique_queue() -> AsyncGenerator[str, None]:
    """A fresh queue name, deleted after the test.

    Unique per test run so a leftover message from a previous run cannot
    pollute the count, and so the test cannot collide with a running
    worker (Phase 2.2+).
    """
    name = f"test-positions-{uuid.uuid4().hex}"
    yield name
    # Delete the queue so repeated runs do not accumulate.
    try:
        connection = await aio_pika.connect_robust(settings.RABBITMQ_URL)
        channel = await connection.channel()
        await channel.queue_delete(name)
        await connection.close()
    except Exception:
        # Best-effort cleanup — a leftover queue is not a test failure.
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_message(idx: int) -> PositionMessage:
    """Build a distinct PositionMessage for index ``idx``."""
    return PositionMessage(
        position=GPSPositionUpdate(
            vehicle_id=f"veh-test-{idx}",
            tenant_id="ten-integration",
            lat=-1.9536 + idx * 0.0001,
            lng=30.0606 + idx * 0.0001,
            speed=30 + idx,
            heading=idx * 10,
            fuel=80 - idx,
            engine_status="good",
            timestamp=datetime(2026, 11, 20, 12, 0, idx, tzinfo=timezone.utc),
        ),
        correlation_id=f"corr-{idx}-{uuid.uuid4().hex[:8]}",
        enqueued_at=datetime(2026, 11, 20, 12, 0, idx, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


async def test_publish_consume_round_trip(broker_ready: str, unique_queue: str):
    """Publish 10 messages, consume 10, assert all intact and ACKed."""
    url = broker_ready
    queue_name = unique_queue
    count = 10

    # Build all messages up front so we can compare by correlation_id.
    sent: dict[str, PositionMessage] = {}
    for i in range(count):
        msg = _make_message(i)
        sent[msg.correlation_id] = msg

    # --- Publish ---
    producer = RabbitMQProducer(url)
    try:
        for msg in sent.values():
            await producer.publish(queue_name, msg)
    finally:
        await producer.close()

    # --- Consume ---
    received: dict[str, dict] = {}
    received_all = asyncio.Event()

    async def handler(body: dict) -> None:
        # The consumer hands the handler a dict (deserialized JSON).
        # Re-validate into PositionMessage — this also proves the wire
        # format is parseable by the schema the producer used.
        parsed = PositionMessage.model_validate(body)
        received[parsed.correlation_id] = body
        if len(received) >= count:
            received_all.set()

    stop = asyncio.Event()
    consumer = RabbitMQConsumer(url)
    consumer_task = asyncio.create_task(
        consumer.consume(queue_name, handler, stop=stop)
    )
    try:
        await asyncio.wait_for(received_all.wait(), timeout=15.0)
    finally:
        stop.set()
        # Give the consumer a moment to see the stop event and exit cleanly.
        try:
            await asyncio.wait_for(consumer_task, timeout=10.0)
        except asyncio.TimeoutError:
            consumer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer_task

    # --- Assert: all 10 received ---
    assert len(received) == count, (
        f"Expected {count} messages, got {len(received)}. "
        f"Missing: {set(sent) - set(received)}"
    )
    assert set(received) == set(sent), "correlation_ids must match exactly"

    # --- Assert: payloads intact ---
    for corr_id, original in sent.items():
        body = received[corr_id]
        # Full round-trip: validate the received dict back into the schema
        # and compare model_dump() to the original. Any lost or coerced
        # field shows up as a diff.
        restored = PositionMessage.model_validate(body)
        assert (
            restored.model_dump() == original.model_dump()
        ), f"Round-trip mismatch for {corr_id}"
        # Spot-check the wire format is snake_case (producer contract).
        assert "correlation_id" in body
        assert "correlationId" not in body

    # --- Assert: queue is empty (equivalent to "all ACKed") ---
    # If any message had been NACKed with requeue=True, it would still be
    # in the queue. An empty queue proves every message was ACKed.
    connection = await aio_pika.connect_robust(url)
    try:
        channel = await connection.channel()
        q = await channel.declare_queue(queue_name, durable=True, passive=True)
        assert q.declaration_result.message_count == 0, (
            f"Queue has {q.declaration_result.message_count} messages "
            "remaining — some were not ACKed"
        )
    finally:
        await connection.close()
