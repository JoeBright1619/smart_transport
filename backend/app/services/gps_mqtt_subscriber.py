"""MQTT subscriber for GPS position updates.

Receives validated ``GPSPositionUpdate`` messages from the MQTT topic
``gps/+/+/position`` and enqueues them onto RabbitMQ for asynchronous
processing by ``app.workers.gps_worker``.

The subscriber does **not** touch the database. It deserializes, wraps the
position in a ``PositionMessage`` envelope, and publishes. All DB writes
(vehicle update, telemetry insert, alert generation) happen in the worker
process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from concurrent.futures import Future
from datetime import datetime, timezone

from pydantic import ValidationError

from app.core.mqtt_client import MQTTClient
from app.queue import queue_producer
from app.queue.messages import PositionMessage
from app.queue.producer import QueueProducer
from app.schemas.gps import GPSPositionUpdate

logger = logging.getLogger(__name__)

GPS_POSITION_TOPIC = "gps/+/+/position"
POSITIONS_QUEUE = "positions"


class GPSMQTTSubscriber:
    """Subscribe to MQTT GPS position updates and enqueue them for processing."""

    def __init__(
        self,
        mqtt_client: MQTTClient,
        loop: asyncio.AbstractEventLoop,
        *,
        producer: QueueProducer | None = None,
    ) -> None:
        self.mqtt_client = mqtt_client
        self.loop = loop
        # Default to the module singleton so existing construction sites
        # (and ``main.lifespan``) keep working. Tests inject a fake.
        self.producer: QueueProducer = producer or queue_producer

    def start(self) -> None:
        """Start listening for GPS position updates."""
        self.mqtt_client.client.on_message = self.on_message

        result, mid = self.mqtt_client.client.subscribe(GPS_POSITION_TOPIC)

        if result != 0:
            raise RuntimeError(
                f"Failed to subscribe to {GPS_POSITION_TOPIC}: rc={result}"
            )

        logger.info(
            "Subscribed to GPS position topic: %s (mid=%s)",
            GPS_POSITION_TOPIC,
            mid,
        )

    def on_message(self, client, userdata, message) -> None:
        """Validate an incoming MQTT message and enqueue it for processing."""
        logger.info("Received GPS MQTT message: topic=%s", message.topic)

        try:
            payload = json.loads(message.payload.decode("utf-8"))
            position = GPSPositionUpdate.model_validate(payload)

        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error(
                "Invalid GPS MQTT payload on topic %s: %s",
                message.topic,
                exc,
            )
            return

        except ValidationError as exc:
            logger.error(
                "GPS position validation failed on topic %s: %s",
                message.topic,
                exc,
            )
            return

        future = asyncio.run_coroutine_threadsafe(
            self._enqueue_position(position),
            self.loop,
        )

        future.add_done_callback(self._handle_processing_result)
        logger.info("ENQUEUING GPS UPDATE: %s", position.vehicle_id)

    async def _enqueue_position(
        self,
        position: GPSPositionUpdate,
    ) -> None:
        """Wrap the validated position and publish it to the positions queue."""
        message = PositionMessage(
            position=position,
            correlation_id=str(uuid.uuid4()),
            enqueued_at=datetime.now(timezone.utc),
        )
        await self.producer.publish(POSITIONS_QUEUE, message)
        logger.info(
            "Enqueued GPS update for vehicle %s (correlation_id=%s)",
            position.vehicle_id,
            message.correlation_id,
        )

    @staticmethod
    def _handle_processing_result(
        future: Future[None],
    ) -> None:
        """Log exceptions from asynchronous enqueueing."""
        try:
            future.result()
        except Exception:
            logger.exception("Failed to enqueue GPS position update")
