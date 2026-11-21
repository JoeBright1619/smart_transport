"""Publish synthetic position messages for end-to-end verification.

Usage (from the repo root, inside the backend container or a venv with
``aio-pika`` installed):

    python -m scripts.publish_test_positions --count 50
    python -m scripts.publish_test_positions --count 50 --correlation-prefix verify-2.5

Each message is a ``PositionMessage`` wrapping a synthetic ``GPSPositionUpdate``
for a real vehicle (queried from the DB) or a synthetic vehicle id. The
correlation_id is ``{prefix}-{i}`` so a verification run can be traced
through the worker logs: every published correlation_id must appear in the
worker's "Processed position" lines.

Used by Task 2.5 (graceful shutdown verification) and Phase 7 (end-to-end
verification). No production use.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.vehicle import Vehicle
from app.queue.messages import PositionMessage
from app.queue.rabbitmq import RabbitMQProducer
from app.schemas.gps import GPSPositionUpdate

logger = logging.getLogger(__name__)


async def _pick_vehicle() -> tuple[str, str] | None:
    """Return (vehicle_id, tenant_id) for the first non-deleted vehicle,
    or None if the DB has no vehicles."""
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(Vehicle.id, Vehicle.tenant_id)
                .where(Vehicle.is_deleted.is_(False))
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row else None


async def main(count: int, correlation_prefix: str) -> None:
    vehicle = await _pick_vehicle()
    if vehicle is None:
        logger.error("No vehicles in the DB; seed first (python -m app.core.seed)")
        sys.exit(1)
    vehicle_id, tenant_id = vehicle
    logger.info("Publishing %d positions for vehicle %s", count, vehicle_id)

    producer = RabbitMQProducer()
    try:
        for i in range(count):
            position = GPSPositionUpdate(
                vehicle_id=vehicle_id,
                tenant_id=tenant_id,
                lat=-1.95 + i * 0.0001,
                lng=30.06 + i * 0.0001,
                speed=20,
                heading=90,
                fuel=80,
                engine_status="good",
                timestamp=datetime.now(timezone.utc),
            )
            message = PositionMessage(
                position=position,
                correlation_id=f"{correlation_prefix}-{i}",
                enqueued_at=datetime.now(timezone.utc),
            )
            await producer.publish("positions", message)
    finally:
        await producer.close()
    logger.info("Published %d messages (prefix=%s)", count, correlation_prefix)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--correlation-prefix", default="verify")
    return p.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)-5s %(message)s")
    args = _parse_args()
    asyncio.run(main(args.count, args.correlation_prefix))
