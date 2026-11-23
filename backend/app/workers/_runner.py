"""Shared worker run-loop.

Both ``gps_worker`` and ``occupancy_worker`` consume one queue with one
handler and need the same startup-retry behaviour (retry on
``AMQPConnectionError`` instead of crash-looping under
``restart: unless-stopped``). This module holds that loop once.

Not a public API — workers call :func:`run_worker`; nothing else should.
"""

from __future__ import annotations

import asyncio
import logging

import aio_pika

from app.core.config import settings
from app.queue.consumer import MessageHandler
from app.queue.rabbitmq import RabbitMQConsumer

logger = logging.getLogger(__name__)


async def run_worker(
    *,
    worker_name: str,
    queue_name: str,
    handler: MessageHandler,
    consumer: RabbitMQConsumer | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Consume ``queue_name`` with ``handler`` until ``stop`` is set.

    Retries every ``settings.WORKER_STARTUP_RETRY_SECONDS`` when the broker
    is unreachable, instead of crash-looping. Once connected,
    ``aio_pika.connect_robust`` handles mid-run reconnects; this loop only
    covers the cold-start case.

    ``consumer`` and ``stop`` are injectable for tests. Production passes
    neither: the function constructs a ``RabbitMQConsumer`` and creates its
    own stop event (with SIGTERM/SIGINT handlers installed by the caller).
    """
    if stop is None:
        stop = asyncio.Event()
    if consumer is None:
        consumer = RabbitMQConsumer()

    logger.info("%s starting; consuming from %s", worker_name, queue_name)
    try:
        while not stop.is_set():
            try:
                await consumer.consume(queue_name, handler, stop=stop)
                break  # clean exit: stop was set
            except (
                aio_pika.exceptions.AMQPConnectionError,
                aio_pika.exceptions.AMQPChannelError,
            ) as exc:
                if stop.is_set():
                    break
                logger.warning(
                    "%s: broker unavailable (%r); retrying in %ds",
                    worker_name,
                    exc,
                    settings.WORKER_STARTUP_RETRY_SECONDS,
                )
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=settings.WORKER_STARTUP_RETRY_SECONDS,
                    )
                except asyncio.TimeoutError:
                    continue
                break  # stop was set during the backoff
    finally:
        await consumer.close()
        logger.info("%s stopped", worker_name)
