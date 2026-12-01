"""Integration test for the poison-message → DLQ → inspect flow.

Marked ``integration``: requires a running RabbitMQ broker. Skips cleanly
if the broker is unreachable.

Uses a unique queue per test run so it never collides with the real
``positions`` / ``positions.dlq`` and leaves nothing behind on success or
failure.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator

from urllib.parse import urlparse

import aio_pika
import pytest

from app.core.config import settings
from app.queue.messages import DLQEnvelope
from app.queue.rabbitmq import RabbitMQConsumer

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def broker_ready() -> str:
    """Skip the test if RabbitMQ isn't reachable."""
    url = settings.RABBITMQ_URL
    parsed = urlparse(url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5672
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=2.0
        )
        writer.close()
        await writer.wait_closed()
    except Exception as exc:
        pytest.skip(f"RabbitMQ not reachable at {host}:{port}: {exc}")
    return url


@pytest.fixture
async def unique_queues(broker_ready: str) -> AsyncGenerator[tuple[str, str], None]:
    """Return (main, dlq) with a unique name; delete both after."""
    base = f"test-poison-{uuid.uuid4().hex}"
    main, dlq = base, f"{base}.dlq"
    yield main, dlq
    try:
        conn = await aio_pika.connect(settings.RABBITMQ_URL)
        ch = await conn.channel()
        await ch.queue_delete(main)
        await ch.queue_delete(dlq)
        await conn.close()
    except Exception:
        pass  # best-effort cleanup


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


async def test_poison_message_routed_to_dlq_and_inspectable(
    broker_ready: str, unique_queues: tuple[str, str]
) -> None:
    main_name, dlq_name = unique_queues

    # 1. Publish a poison message directly to the main queue. Not a valid
    #    PositionMessage — the handler will raise regardless. Using raw
    #    aio_pika because the body isn't a BaseModel (simulating a buggy
    #    producer that bypassed the subscriber's validation).
    poison_body = json.dumps({"not": "a position message"}).encode("utf-8")
    connection = await aio_pika.connect(broker_ready)
    try:
        channel = await connection.channel()
        await channel.declare_queue(main_name, durable=True)
        await channel.default_exchange.publish(
            aio_pika.Message(
                body=poison_body,
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                content_type="application/json",
            ),
            routing_key=main_name,
        )
    finally:
        await connection.close()

    # 2. Run a consumer with a handler that always raises. max_retries=2
    #    keeps the test fast: initial attempt + 2 retries → 3rd failure
    #    routes to DLQ.
    attempts_seen = 0

    async def failing_handler(_body: dict) -> None:
        nonlocal attempts_seen
        attempts_seen += 1
        raise RuntimeError(f"poison attempt {attempts_seen}")

    stop = asyncio.Event()

    async def stop_when_dlq_has_message() -> None:
        conn = await aio_pika.connect_robust(broker_ready)
        try:
            ch = await conn.channel()
            while not stop.is_set():
                q = await ch.declare_queue(dlq_name, durable=True)  # non-passive
                if q.declaration_result.message_count > 0:
                    stop.set()
                    return
                await asyncio.sleep(0.2)
        finally:
            await conn.close()

    consumer = RabbitMQConsumer(broker_ready, max_retries=2)
    consumer_task = asyncio.create_task(
        consumer.consume(main_name, failing_handler, stop=stop)
    )
    watcher_task = asyncio.create_task(stop_when_dlq_has_message())

    try:
        await asyncio.wait_for(watcher_task, timeout=15.0)
    finally:
        stop.set()
        try:
            await asyncio.wait_for(consumer_task, timeout=5.0)
        except asyncio.TimeoutError:
            consumer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer_task

    # 3. Consumer saw 3 failures (initial + 2 retries) before DLQ'ing.
    assert attempts_seen == 3, (
        f"expected 3 handler attempts (initial + 2 retries), " f"got {attempts_seen}"
    )

    # 4. The DLQ has exactly one message, and it's a valid DLQEnvelope.
    conn = await aio_pika.connect(broker_ready)
    try:
        ch = await conn.channel()
        dlq = await ch.declare_queue(dlq_name, durable=True, passive=True)
        assert dlq.declaration_result.message_count == 1
        msg = await dlq.get(no_ack=False)
        try:
            envelope = DLQEnvelope.model_validate_json(msg.body)
        finally:
            await msg.nack(requeue=True)
    finally:
        await conn.close()

    assert envelope.queue == main_name
    assert envelope.attempts == 2  # max_retries; the initial attempt is #0
    assert envelope.error_type == "RuntimeError"
    assert envelope.error_message.startswith("poison attempt")
    assert envelope.original == {"not": "a position message"}
    assert envelope.failed_at.tzinfo is not None

    # 5. The inspector CLI can read it (count == 1).
    from scripts import inspect_dlq

    conn = await aio_pika.connect(broker_ready)
    try:
        ch = await conn.channel()
        count = await inspect_dlq._list_messages(ch, dlq_name, as_json=True)
    finally:
        await conn.close()
    assert count == 1
