"""GPS position worker.

Consumes :class:`PositionMessage` envelopes from the ``positions`` RabbitMQ
queue, runs the synchronous :func:`process_gps_update` against a fresh DB
session per message, and commits.

The MQTT subscriber (``app.services.gps_mqtt_subscriber``) is the producer;
this worker is the consumer. The two run in separate processes so a slow
database write never blocks MQTT ingestion.

CLI entry (used by ``docker compose`` and manual runs):

    python -m app.workers.gps_worker

Shutdown: SIGTERM / SIGINT set a stop event; the consumer finishes the
in-flight message and exits within ~1s (its ``get(timeout=1.0)`` cycle).
"""

from __future__ import annotations

import aio_pika
import asyncio
import logging
import signal

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.queue.messages import PositionMessage
from app.queue.rabbitmq import RabbitMQConsumer
from app.services.gps_handler import process_gps_update

logger = logging.getLogger(__name__)

POSITIONS_QUEUE = "positions"


async def _handle(body: dict) -> None:
    """Process one position message.

    Opens a fresh session per message so a handler failure cannot poison
    the session for the next message. Raises on failure — the consumer
    translates the exception into a NACK (requeue=True). Retry/DLQ policy
    lives in the consumer/worker above this handler (Task 2.3, Phase 4).

    Session ownership: opened here, committed here, closed here. ``process_gps_update``
    does not commit; the worker owns the transaction boundary. This mirrors
    the pre-migration ``_process_position`` behavior in the MQTT subscriber.
    """
    message = PositionMessage.model_validate(body)
    async with AsyncSessionLocal() as db:
        result = await process_gps_update(db, message.position)
        await db.commit()
        logger.info(
            "Processed position for vehicle %s (correlation_id=%s, status=%s)",
            message.position.vehicle_id,
            message.correlation_id,
            result.get("status"),
        )


def _install_signal_handlers(stop: asyncio.Event) -> None:
    """Register SIGTERM/SIGINT handlers that set ``stop``.

    Uses ``signal.signal`` rather than ``loop.add_signal_handler`` because
    the latter raises ``NotImplementedError`` on Windows. ``ValueError``
    is caught for the case where this is called off the main thread (e.g.
    under some test runners), where signal registration is not permitted;
    in that case tests set ``stop`` directly.
    """

    def _shutdown(signum: int, _frame) -> None:
        logger.info("Received signal %s; setting stop", signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass


async def run(stop: asyncio.Event | None = None) -> None:
    """Run the worker loop until ``stop`` is set (or SIGTERM/SIGINT).

    If the broker is not yet reachable at startup, retries every
    ``WORKER_STARTUP_RETRY_SECONDS`` instead of crash-looping under
    ``restart: unless-stopped``. Once connected, ``aio_pika.connect_robust``
    handles mid-run reconnects; this loop only covers the cold-start case.
    """
    if stop is None:
        stop = asyncio.Event()
        _install_signal_handlers(stop)

    consumer = RabbitMQConsumer()
    logger.info("GPS worker starting; consuming from %s", POSITIONS_QUEUE)
    try:
        while not stop.is_set():
            try:
                await consumer.consume(POSITIONS_QUEUE, _handle, stop=stop)
                break  # clean exit (stop was set)
            except (
                aio_pika.exceptions.AMQPConnectionError,
                aio_pika.exceptions.AMQPChannelError,
            ) as exc:
                if stop.is_set():
                    break
                logger.warning(
                    "Broker unavailable (%r); retrying in %ds",
                    exc,
                    settings.WORKER_STARTUP_RETRY_SECONDS,
                )
                try:
                    await asyncio.wait_for(
                        stop.wait(), timeout=settings.WORKER_STARTUP_RETRY_SECONDS
                    )
                except asyncio.TimeoutError:
                    continue
                # stop was set during the wait
                break
    finally:
        await consumer.close()
        logger.info("GPS worker stopped")


def main() -> None:
    """CLI entrypoint: ``python -m app.workers.gps_worker``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
