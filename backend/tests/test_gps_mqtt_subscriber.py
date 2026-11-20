"""Tests for MQTT GPS position subscriber.

Follows the split established in ``test_gps_mqtt_integration.py``: the
synchronous ``on_message`` path (JSON parsing, schema validation, scheduling)
is tested without driving ``run_coroutine_threadsafe``; the async enqueue
path (``_enqueue_position``) is awaited directly. Bridging the two via
``run_coroutine_threadsafe`` is unreliable under pytest-asyncio + the
in-memory engine and is not how this suite tests MQTT callbacks.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from app.queue.messages import PositionMessage
from app.schemas.gps import GPSPositionUpdate
from tests.queue.fakes import FakeQueueProducer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _valid_payload() -> dict:
    return {
        "vehicle_id": "veh-123",
        "tenant_id": "tenant-1",
        "registration_number": "RAD 001 A",
        "lat": -1.9536,
        "lng": 30.0606,
        "speed": 45,
        "heading": 90,
        "fuel": 85,
        "engine_status": "good",
        "timestamp": "2026-09-24T09:00:00Z",
        "source": "gps_service",
        "device_id": "gps-001",
    }


def _make_subscriber(*, producer: FakeQueueProducer | None = None):
    """Construct a subscriber with a fake producer and a MagicMock loop.

    The loop is never actually used because ``on_message`` is tested with
    ``asyncio.run_coroutine_threadsafe`` patched out — we assert it was
    *called* (i.e. the coroutine was scheduled), not that it ran.
    """
    from app.services.gps_mqtt_subscriber import GPSMQTTSubscriber

    mock_mqtt_client = MagicMock()
    mock_mqtt_client.client = MagicMock()
    return (
        GPSMQTTSubscriber(
            mock_mqtt_client,
            loop=MagicMock(),
            producer=producer or FakeQueueProducer(),
        ),
        mock_mqtt_client,
    )


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


class TestGPSMQTTSubscriberInit:
    def test_subscriber_initialization(self):
        """Subscriber stores the MQTT client and the injected producer."""
        from app.services.gps_mqtt_subscriber import GPSMQTTSubscriber

        mock_mqtt_client = MagicMock()
        fake_producer = FakeQueueProducer()
        subscriber = GPSMQTTSubscriber(
            mock_mqtt_client, loop=MagicMock(), producer=fake_producer
        )
        assert subscriber.mqtt_client == mock_mqtt_client
        assert subscriber.producer is fake_producer

    def test_subscriber_defaults_to_singleton(self):
        """Without an explicit producer, the module singleton is used so
        production wiring in ``main.lifespan`` is unchanged."""
        from app.queue import queue_producer
        from app.services.gps_mqtt_subscriber import GPSMQTTSubscriber

        subscriber = GPSMQTTSubscriber(MagicMock(), loop=MagicMock())
        assert subscriber.producer is queue_producer

    def test_subscriber_topic_pattern(self):
        from app.services.gps_mqtt_subscriber import GPS_POSITION_TOPIC

        assert GPS_POSITION_TOPIC == "gps/+/+/position"


# ---------------------------------------------------------------------------
# on_message — synchronous validation and dispatch
# ---------------------------------------------------------------------------


class TestGPSMQTTSubscriberOnMessage:
    @patch("app.services.gps_mqtt_subscriber.asyncio.run_coroutine_threadsafe")
    def test_on_message_valid_payload_schedules_enqueue(self, mock_schedule):
        """Valid payload: parsed, validated, and ``_enqueue_position`` is
        scheduled onto the loop. The coroutine itself is not driven here;
        ``_enqueue_position`` has its own tests below."""
        subscriber, mock_mqtt_client = _make_subscriber()

        mock_message = MagicMock()
        mock_message.topic = "gps/tenant-1/veh-123/position"
        mock_message.payload = json.dumps(_valid_payload()).encode("utf-8")

        with patch("app.services.gps_mqtt_subscriber.logger") as mock_logger:
            subscriber.on_message(mock_mqtt_client.client, None, mock_message)
            mock_logger.info.assert_called()

        # The coroutine was scheduled exactly once.
        mock_schedule.assert_called_once()
        scheduled_coro = mock_schedule.call_args[0][0]
        # It is a coroutine object for ``_enqueue_position``; close it to
        # avoid an "unawaited coroutine" warning (we don't need its result).
        assert hasattr(scheduled_coro, "send")
        scheduled_coro.close()

    @patch("app.services.gps_mqtt_subscriber.asyncio.run_coroutine_threadsafe")
    def test_on_message_invalid_json_does_not_schedule(self, mock_schedule):
        """Invalid JSON: logged as error, nothing scheduled."""
        subscriber, mock_mqtt_client = _make_subscriber()

        mock_message = MagicMock()
        mock_message.topic = "gps/tenant-1/veh-123/position"
        mock_message.payload = b"invalid json"

        with patch("app.services.gps_mqtt_subscriber.logger") as mock_logger:
            subscriber.on_message(mock_mqtt_client.client, None, mock_message)
            mock_logger.error.assert_called()
            assert "Invalid GPS MQTT payload" in mock_logger.error.call_args[0][0]

        mock_schedule.assert_not_called()

    @patch("app.services.gps_mqtt_subscriber.asyncio.run_coroutine_threadsafe")
    def test_on_message_invalid_schema_does_not_schedule(self, mock_schedule):
        """Schema failure: logged as error, nothing scheduled."""
        subscriber, mock_mqtt_client = _make_subscriber()

        payload = {"vehicle_id": "veh-123"}
        mock_message = MagicMock()
        mock_message.topic = "gps/tenant-1/veh-123/position"
        mock_message.payload = json.dumps(payload).encode("utf-8")

        with patch(
            "app.services.gps_mqtt_subscriber.GPSPositionUpdate"
        ) as mock_gps_update:
            mock_gps_update.model_validate.side_effect = (
                ValidationError.from_exception_data(
                    "GPSPositionUpdate",
                    [
                        {
                            "type": "missing",
                            "loc": ("lat",),
                            "msg": "Field required",
                            "input": payload,
                        }
                    ],
                )
            )
            with patch("app.services.gps_mqtt_subscriber.logger") as mock_logger:
                subscriber.on_message(mock_mqtt_client.client, None, mock_message)
                mock_logger.error.assert_called()
                assert "validation failed" in mock_logger.error.call_args[0][0].lower()

        mock_schedule.assert_not_called()


# ---------------------------------------------------------------------------
# _enqueue_position — async publish path (awaited directly)
# ---------------------------------------------------------------------------


class TestGPSMQTTSubscriberEnqueue:
    async def test_enqueue_publishes_position_message(self):
        """``_enqueue_position`` wraps the payload in a ``PositionMessage``
        (with ``correlation_id`` + ``enqueued_at``) and publishes to
        ``positions``."""
        from app.services.gps_mqtt_subscriber import (
            POSITIONS_QUEUE,
            GPSMQTTSubscriber,
        )

        fake_producer = FakeQueueProducer()
        subscriber = GPSMQTTSubscriber(
            MagicMock(), loop=MagicMock(), producer=fake_producer
        )

        position = GPSPositionUpdate(
            vehicle_id="veh-123",
            tenant_id="ten-1",
            lat=-1.95,
            lng=30.06,
            speed=45,
            heading=90,
            fuel=85,
            timestamp=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        )

        await subscriber._enqueue_position(position)

        assert fake_producer.queues[POSITIONS_QUEUE].qsize() == 1
        raw = fake_producer.queues[POSITIONS_QUEUE].get_nowait()
        parsed = PositionMessage.model_validate_json(raw)
        assert parsed.position.vehicle_id == "veh-123"
        assert parsed.correlation_id
        assert parsed.enqueued_at.tzinfo is not None

    async def test_enqueue_generates_unique_correlation_ids(self):
        """Each enqueue gets a distinct ``correlation_id`` so a position can
        be traced end-to-end (subscriber log → queue → worker log)."""
        from app.services.gps_mqtt_subscriber import GPSMQTTSubscriber

        fake_producer = FakeQueueProducer()
        subscriber = GPSMQTTSubscriber(
            MagicMock(), loop=MagicMock(), producer=fake_producer
        )

        position = GPSPositionUpdate(
            vehicle_id="veh-123",
            tenant_id="ten-1",
            lat=-1.95,
            lng=30.06,
            speed=45,
            heading=90,
            fuel=85,
            timestamp=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        )

        await subscriber._enqueue_position(position)
        await subscriber._enqueue_position(position)

        raw1 = fake_producer.queues["positions"].get_nowait()
        raw2 = fake_producer.queues["positions"].get_nowait()
        c1 = PositionMessage.model_validate_json(raw1).correlation_id
        c2 = PositionMessage.model_validate_json(raw2).correlation_id
        assert c1 != c2

    async def test_enqueue_uses_singleton_queue_name(self):
        """The queue name comes from the module constant, not a magic string."""
        from app.services.gps_mqtt_subscriber import (
            POSITIONS_QUEUE,
            GPSMQTTSubscriber,
        )

        fake_producer = FakeQueueProducer()
        subscriber = GPSMQTTSubscriber(
            MagicMock(), loop=MagicMock(), producer=fake_producer
        )

        position = GPSPositionUpdate(
            vehicle_id="veh-123",
            tenant_id="ten-1",
            lat=-1.95,
            lng=30.06,
            speed=45,
            heading=90,
            fuel=85,
            timestamp=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        )

        await subscriber._enqueue_position(position)

        assert POSITIONS_QUEUE in fake_producer.queues
