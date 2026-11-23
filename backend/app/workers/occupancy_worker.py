"""Occupancy event worker.

Consumes :class:`OccupancyMessage` envelopes from the ``occupancy`` RabbitMQ
queue, runs :func:`occupancy_service.record` against a fresh DB session per
message, commits, and (on a newly inserted event) broadcasts the
``vehicle_occupancy_updated`` message to the tenant's WebSocket clients via
Redis pub/sub.

The broadcast is best-effort: if Redis is unavailable, the DB write still
stands and the message is ACKed (not retried). A retry would be a no-op
insert under ``ON CONFLICT DO NOTHING`` and would not re-broadcast, so
retrying buys nothing — only the DB write matters.

CLI entry (used by ``docker compose`` and manual runs):

    python -m app.workers.occupancy_worker
"""

from __future__ import annotations

import asyncio
import logging
import signal

from app.core.database import AsyncSessionLocal
from app.queue.messages import OccupancyMessage
from app.queue.rabbitmq import RabbitMQConsumer
from app.services.occupancy_service import record
from app.websocket.manager import manager
from app.workers._runner import run_worker

logger = logging.getLogger(__name__)

OCCUPANCY_QUEUE = "occupancy"


async def _handle(body: dict) -> None:
    """Process one occupancy message.

    Opens a fresh session per message. Commits the insert, then broadcasts
    the occupancy update to the tenant's WebSocket clients (via Redis,
    ``manager.publish_to_tenant``) only if the record was newly inserted —
    duplicates are invisible to clients.

    Raises on DB failure (consumer NACKs → retry). Broadcast failures are
    logged and swallowed: the DB write is committed, retrying the message
    would be a no-op insert and would not re-broadcast.
    """
    message = OccupancyMessage.model_validate(body)
    async with AsyncSessionLocal() as db:
        result = await record(db, message.event)
        await db.commit()
        logger.info(
            "Processed occupancy for vehicle %s (key=%s correlation_id=%s "
            "inserted=%s)",
            message.event.vehicle_id,
            message.event.idempotency_key,
            message.correlation_id,
            result.inserted,
        )

    if result.inserted:
        remaining_seats = (
            max(0, result.seating_capacity - message.event.onboard)
            if result.seating_capacity is not None
            else None
        )
        try:
            await manager.publish_to_tenant(
                message.event.tenant_id,
                {
                    "type": "vehicle_occupancy_updated",
                    "vehicleId": message.event.vehicle_id,
                    "currentOccupancy": message.event.onboard,
                    "seatingCapacity": result.seating_capacity,
                    "remainingSeats": remaining_seats,
                },
            )
        except Exception:
            logger.exception(
                "Failed to broadcast occupancy update for vehicle %s; "
                "DB write is committed, broadcast skipped",
                message.event.vehicle_id,
            )


def _install_signal_handlers(stop: asyncio.Event) -> None:
    """Register SIGTERM/SIGINT handlers that set ``stop``. Windows-safe."""

    def _shutdown(signum: int, _frame) -> None:
        logger.info("Received signal %s; setting stop", signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass


async def run(
    stop: asyncio.Event | None = None,
    *,
    consumer: RabbitMQConsumer | None = None,
) -> None:
    """Run the occupancy worker until ``stop`` is set (or SIGTERM/SIGINT)."""
    if stop is None:
        stop = asyncio.Event()
        _install_signal_handlers(stop)
    await run_worker(
        worker_name="Occupancy worker",
        queue_name=OCCUPANCY_QUEUE,
        handler=_handle,
        consumer=consumer,
        stop=stop,
    )


def main() -> None:
    """CLI entrypoint: ``python -m app.workers.occupancy_worker``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
