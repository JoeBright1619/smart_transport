"""RabbitMQ implementation of the queue producer/consumer protocols.

:class:`RabbitMQProducer` publishes validated Pydantic models to a durable
queue using ``aio-pika``, with publisher confirms enabled so a nack or
unroutable message raises. :class:`RabbitMQConsumer` drains a queue, calling
a handler per message, ACK on success / NACK-with-requeue on failure.

Neither class touches the network at construction time. Connections are
opened lazily on first use and closed explicitly via ``close()``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Awaitable, Callable

import aio_pika
from aio_pika import DeliveryMode, Message
from pydantic import BaseModel

from app.core.config import settings
from app.queue.messages import DLQEnvelope

logger = logging.getLogger(__name__)

ConnectFactory = Callable[..., Awaitable[Any]]


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------


class RabbitMQProducer:
    """Publishes JSON messages to a named RabbitMQ queue.

    Satisfies :class:`app.queue.producer.QueueProducer` structurally.

    Parameters
    ----------
    url:
        AMQP URL. Defaults to ``settings.RABBITMQ_URL``. Tests pass a
        dummy URL because they replace ``connect_factory``.
    connect_factory:
        Async factory used to open the connection. Defaults to
        ``aio_pika.connect_robust`` with ``publisher_confirms=True``.
        Overridden in tests to avoid the network.
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        connect_factory: ConnectFactory | None = None,
    ) -> None:
        self._url = url or settings.RABBITMQ_URL
        self._connect_factory = connect_factory or self._default_connect
        self._connection: Any = None
        self._channel: Any = None
        self._declared_queues: set[str] = set()
        self._lock = asyncio.Lock()

    async def _default_connect(self) -> Any:
        return await aio_pika.connect_robust(self._url, publisher_confirms=True)

    async def _ensure_connected(self) -> None:
        """Open the connection and channel if not already open.

        Serialized via ``self._lock`` so concurrent first publishes do not
        race into two connections.
        """
        if self._channel is not None:
            return
        async with self._lock:
            if self._channel is not None:  # double-checked under lock
                return
            self._connection = await self._connect_factory()
            self._channel = await self._connection.channel()
            self._declared_queues.clear()
            logger.info("RabbitMQ producer connected to %s", self._url)

    async def _reset(self) -> None:
        """Drop a broken channel/connection so the next publish reconnects.

        Called when ``aio-pika`` reports the channel invalid (e.g. the broker
        dropped the connection and ``connect_robust`` reconnected the
        transport but the ``Channel`` object is stale).
        """
        self._channel = None
        self._connection = None
        self._declared_queues.clear()

    async def _do_publish(self, queue_name: str, message: BaseModel) -> None:
        await self._ensure_connected()
        if queue_name not in self._declared_queues:
            await self._channel.declare_queue(queue_name, durable=True)
            self._declared_queues.add(queue_name)
        body = message.model_dump_json().encode("utf-8")
        amqp_message = Message(
            body=body,
            delivery_mode=DeliveryMode.PERSISTENT,
            content_type="application/json",
        )
        await self._channel.default_exchange.publish(
            amqp_message,
            routing_key=queue_name,
        )

    async def publish(self, queue_name: str, message: BaseModel) -> None:
        """Serialize ``message`` and publish it to ``queue_name``.

        Raises
        ------
        aio_pika.exceptions.DeliveryError
            If publisher confirms report a nack or the message is unroutable.
        aio_pika.exceptions.AMQPConnectionError
            If the initial connection cannot be established.
        """
        try:
            await self._do_publish(queue_name, message)
        except (
            aio_pika.exceptions.ChannelInvalidStateError,
            aio_pika.exceptions.AMQPConnectionError,
        ):
            logger.warning("RabbitMQ channel invalid; reconnecting once")
            await self._reset()
            await self._do_publish(queue_name, message)

    async def close(self) -> None:
        """Close the channel and connection if open. Idempotent."""
        channel, self._channel = self._channel, None
        connection, self._connection = self._connection, None
        self._declared_queues.clear()
        if channel is not None:
            await channel.close()
        if connection is not None:
            await connection.close()


# ---------------------------------------------------------------------------
# Consumer
# ---------------------------------------------------------------------------


class RabbitMQConsumer:
    """Consumes JSON messages from a RabbitMQ queue, invoking a handler.

    Satisfies :class:`app.queue.consumer.QueueConsumer` structurally.

    The consumer does not know about message schemas — the handler receives
    the raw deserialized dict. ACKs on handler success, NACKs **with requeue**
    on handler exception. The worker above this layer (Phase 2/3) counts
    attempts and routes to a DLQ when the retry limit is hit; the consumer
    does not implement retry policy.
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        connect_factory: ConnectFactory | None = None,
        prefetch_count: int = 1,
        max_retries: int | None = None,
    ) -> None:
        self._url = url or settings.RABBITMQ_URL
        self._connect_factory = connect_factory or self._default_connect
        self._prefetch_count = prefetch_count
        self._max_retries = (
            max_retries if max_retries is not None else settings.WORKER_MAX_RETRIES
        )
        self._connection: Any = None
        self._channel: Any = None

    async def _default_connect(self) -> Any:
        return await aio_pika.connect_robust(self._url, publisher_confirms=True)

    async def consume(
        self,
        queue_name: str,
        handler: Callable[[dict], Awaitable[None]],
        *,
        stop: asyncio.Event,
    ) -> None:
        """Consume ``queue_name`` until ``stop`` is set.

        ACK on handler success. On handler exception, retry per the
        ``x-retry-count`` header up to ``max_retries``: re-publish the
        message with an incremented header and ACK the original. Once
        ``x-retry-count`` reaches ``max_retries``, the message is dropped
        (``reject(requeue=False)``) — Phase 4 will route it to a DLQ
        instead.

        Polls ``queue.get(timeout=1.0)`` so ``stop`` is checked at least
        once per second even when the queue is idle. Messages in flight when
        ``stop`` is set are requeued for the next consumer.
        """
        self._connection = await self._connect_factory()
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=self._prefetch_count)

        queue = await self._channel.declare_queue(queue_name, durable=True)
        dlq_name = f"{queue_name}.dlq"
        await self._channel.declare_queue(dlq_name, durable=True)
        logger.info(
            "RabbitMQ consumer started: queue=%s dlq=%s prefetch=%d max_retries=%d",
            queue_name,
            dlq_name,
            self._prefetch_count,
            self._max_retries,
        )

        try:
            while not stop.is_set():
                try:
                    message = await queue.get(timeout=1.0)
                except aio_pika.exceptions.QueueEmpty:
                    # No message within 1s — loop back, re-check stop.
                    continue
                try:
                    body = json.loads(message.body)
                    await handler(body)
                except Exception as exc:
                    await self._handle_failure(message, queue_name, exc)
                else:
                    await message.ack()
        finally:
            if self._channel is not None:
                await self._channel.close()
            if self._connection is not None:
                await self._connection.close()
            self._channel = None
            self._connection = None
            logger.info("RabbitMQ consumer stopped: queue=%s", queue_name)

    async def _handle_failure(
        self,
        message: Any,
        queue_name: str,
        exc: Exception,
    ) -> None:
        """Apply the retry policy to a message whose handler raised.

        - ``x-retry-count`` < ``max_retries``: re-publish the message with
          the header incremented, then ACK the original. Publish-before-ACK
          preserves at-least-once delivery if the re-publish fails.
        - ``x-retry-count`` >= ``max_retries``: drop the message
          (``reject(requeue=False)``). Phase 4 will publish to
          ``{queue_name}.dlq`` instead of dropping.
        """
        headers = dict(message.headers or {})
        retry_count = int(headers.get("x-retry-count", 0))

        if retry_count >= self._max_retries:
            logger.error(
                "Message on %s exceeded max retries (%d); dropping. error=%r",
                queue_name,
                self._max_retries,
                exc,
            )
            # Phase 4: publish to f"{queue_name}.dlq" then ack() instead.
            await message.reject(requeue=False)
            return

        next_count = retry_count + 1
        logger.warning(
            "Handler failed on %s (attempt %d/%d); re-publishing with "
            "x-retry-count=%d. error=%r",
            queue_name,
            next_count,
            self._max_retries,
            next_count,
            exc,
        )
        retry_message = aio_pika.Message(
            body=message.body,
            headers={**headers, "x-retry-count": next_count},
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
        )
        await self._channel.default_exchange.publish(
            retry_message, routing_key=queue_name
        )
        await message.ack()

    async def _route_to_dlq(
        self,
        message: Any,
        queue_name: str,
        exc: Exception,
    ) -> None:
        """Publish a message to its dead-letter queue and ACK the original."""

        headers = dict(message.headers or {})
        retry_count = int(headers.get("x-retry-count", 0))

        envelope = DLQEnvelope(
            original=json.loads(message.body),
            error_type=type(exc).__name__,
            error_message=str(exc),
            attempts=max(retry_count, 1),
            queue=queue_name,
            failed_at=datetime.now(timezone.utc),
        )
        dlq_message = aio_pika.Message(
            body=envelope.model_dump_json().encode("utf-8"),
            headers=headers,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
        )
        await self._channel.default_exchange.publish(
            dlq_message, routing_key=f"{queue_name}.dlq"
        )
        await message.ack()
        logger.error(
            "Message on %s exceeded max retries (%d); routed to %s.dlq. "
            "error=%s: %s",
            queue_name,
            self._max_retries,
            queue_name,
            envelope.error_type,
            envelope.error_message,
        )

    async def close(self) -> None:
        """Close the channel and connection if open. Idempotent."""
        channel, self._channel = self._channel, None
        connection, self._connection = self._connection, None
        if channel is not None:
            await channel.close()
        if connection is not None:
            await connection.close()
