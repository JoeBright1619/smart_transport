"""RabbitMQ implementation of the queue producer/consumer protocols.

Task 1.3 (this file, producer half): :class:`RabbitMQProducer` publishes
validated Pydantic models to a durable queue using ``aio-pika``, with
publisher confirms enabled so a nack or unroutable message raises.

Task 1.4 (consumer half) adds :class:`RabbitMQConsumer` to this same module.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

import aio_pika
from aio_pika import DeliveryMode, Message
from pydantic import BaseModel

from app.core.config import settings

logger = logging.getLogger(__name__)

ConnectFactory = Callable[..., Awaitable[Any]]


class RabbitMQProducer:
    """Publishes JSON messages to a named RabbitMQ queue."""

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
        if self._channel is not None:
            return
        async with self._lock:
            if self._channel is not None:
                return
            self._connection = await self._connect_factory()
            self._channel = await self._connection.channel()
            self._declared_queues.clear()
            logger.info("RabbitMQ producer connected to %s", self._url)

    async def _reset(self) -> None:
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
        """Serialize ``message`` and publish it to ``queue_name``."""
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
