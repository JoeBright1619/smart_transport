"""MQTT subscriber for occupancy events.

Receives validated ``OccupancyEvent`` messages from the MQTT topic
``gps/+/+/occupancy`` and enqueues them onto RabbitMQ for asynchronous
processing by ``app.workers.occupancy_worker``.

The subscriber does **not** touch the database and does **not** broadcast
to WebSocket clients. It deserializes, wraps the event in an
``OccupancyMessage`` envelope, and publishes. Persistence and the
``vehicle_occupancy_updated`` broadcast happen in the worker process.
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
from app.queue.messages import OccupancyMessage
from app.queue.producer import QueueProducer
from app.schemas.occupancy import OccupancyEvent

logger = logging.getLogger(__name__)

OCCUPANCY_TOPIC = "gps/+/+/occupancy"
OCCUPANCY_QUEUE = "occupancy"


class OccupancyMQTTSubscriber:
    """Subscribe to MQTT occupancy events and enqueue them for processing."""

    def __init__(
        self,
        mqtt_client: MQTTClient,
        loop: asyncio.AbstractEventLoop,
        *,
        producer: QueueProducer | None = None,
    ) -> None:
        self.mqtt_client = mqtt_client
        self.loop = loop
        self.producer: QueueProducer = producer or queue_producer

    def start(self) -> None:
        """Subscribe to the occupancy topic on the shared MQTT client.

        Uses message_callback_add so the GPS subscriber's on_message (the
        paho fallback) is not overwritten. paho routes gps/*/*/occupancy
        messages to this callback and everything else to on_message.
        """
        self.mqtt_client.client.message_callback_add(OCCUPANCY_TOPIC, self.on_message)

        result, mid = self.mqtt_client.client.subscribe(OCCUPANCY_TOPIC)

        if result != 0:
            raise RuntimeError(f"Failed to subscribe to {OCCUPANCY_TOPIC}: rc={result}")

        logger.info(
            "Subscribed to occupancy topic: %s (mid=%s)",
            OCCUPANCY_TOPIC,
            mid,
        )

    def on_message(self, client, userdata, message) -> None:
        """Validate an inbound occupancy message and enqueue it for processing."""
        logger.info("Received occupancy MQTT message: topic=%s", message.topic)

        try:
            payload = json.loads(message.payload.decode("utf-8"))
            event = OccupancyEvent.model_validate(payload)

        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error(
                "Invalid occupancy MQTT payload on topic %s: %s",
                message.topic,
                exc,
            )
            return

        except ValidationError as exc:
            logger.error(
                "Occupancy validation failed on topic %s: %s",
                message.topic,
                exc,
            )
            return

        future = asyncio.run_coroutine_threadsafe(
            self._enqueue_occupancy(event),
            self.loop,
        )
        future.add_done_callback(self._handle_processing_result)
        logger.info(
            "ENQUEUING OCCUPANCY: vehicle=%s key=%s",
            event.vehicle_id,
            event.idempotency_key,
        )

    async def _enqueue_occupancy(self, event: OccupancyEvent) -> None:
        """Wrap the validated event and publish it to the occupancy queue."""
        message = OccupancyMessage(
            event=event,
            correlation_id=str(uuid.uuid4()),
            enqueued_at=datetime.now(timezone.utc),
        )
        await self.producer.publish(OCCUPANCY_QUEUE, message)
        logger.info(
            "Enqueued occupancy for vehicle %s (key=%s correlation_id=%s)",
            event.vehicle_id,
            event.idempotency_key,
            message.correlation_id,
        )

    @staticmethod
    def _handle_processing_result(future: Future[None]) -> None:
        """Log exceptions from asynchronous enqueueing."""
        try:
            future.result()
        except Exception:
            logger.exception("Failed to enqueue occupancy event")
