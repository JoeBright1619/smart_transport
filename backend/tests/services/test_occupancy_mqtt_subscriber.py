"""Tests for OccupancyMQTTSubscriber.

Covers: topic subscription, JSON decode / schema validation drops, and the
enqueue path (wraps the validated event in an OccupancyMessage and
publishes to the occupancy queue). No broker, no DB — the producer is a
FakeQueueProducer injected via the constructor.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from app.queue.messages import OccupancyMessage
from app.schemas.occupancy import OccupancyEvent
from app.services.occupancy_mqtt_subscriber import (
    OCCUPANCY_QUEUE,
    OCCUPANCY_TOPIC,
    OccupancyMQTTSubscriber,
)
from tests.queue.fakes import FakeQueueProducer


def _paho_message(topic: str, payload: dict | bytes) -> MagicMock:
    """Minimal paho MQTTMessage stand-in: .topic and .payload."""
    msg = MagicMock()
    msg.topic = topic
    msg.payload = (
        payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    )
    return msg


def _valid_event() -> dict:
    return {
        "vehicle_id": "veh-1",
        "tenant_id": "ten-1",
        "stop_id": "stop-1",
        "route_id": "route-1",
        "onboard": 10,
        "boardings": 2,
        "alightings": 1,
        "arrival_sequence": 3,
        "position_timestamp": "2026-01-01T00:00:00+00:00",
        "service_timestamp": "2026-01-01T00:00:00+00:00",
        "idempotency_key": "veh-1:stop-1:3",
        "boarded_passenger_ids": [],
        "alighted_passenger_ids": [],
        "revenue_delta": 0.0,
    }


def _make(
    producer: FakeQueueProducer | None = None,
) -> tuple[OccupancyMQTTSubscriber, MagicMock, MagicMock, FakeQueueProducer]:
    mqtt_client = MagicMock()
    mqtt_client.client = MagicMock()
    mqtt_client.client.subscribe.return_value = (0, 123)
    loop = MagicMock(spec=asyncio.AbstractEventLoop)
    fake_producer = producer or FakeQueueProducer()
    sub = OccupancyMQTTSubscriber(
        mqtt_client=mqtt_client, loop=loop, producer=fake_producer
    )
    return sub, mqtt_client, loop, fake_producer


class TestSubscription:
    def test_start_subscribes_to_occupancy_topic(self) -> None:
        sub, mqtt_client, _, _ = _make()
        sub.start()
        mqtt_client.client.subscribe.assert_called_once_with(OCCUPANCY_TOPIC)
        mqtt_client.client.message_callback_add.assert_called_once_with(
            OCCUPANCY_TOPIC, sub.on_message
        )

    def test_start_raises_on_subscribe_failure(self) -> None:
        sub, mqtt_client, _, _ = _make()
        mqtt_client.client.subscribe.return_value = (1, 0)
        with pytest.raises(RuntimeError, match="Failed to subscribe"):
            sub.start()


class TestOnMessage:
    def test_invalid_json_dropped(self) -> None:
        sub, _, _, producer = _make()
        msg = _paho_message("gps/ten-1/veh-1/occupancy", b"not-json")

        with patch(
            "app.services.occupancy_mqtt_subscriber.asyncio.run_coroutine_threadsafe"
        ) as rct:
            sub.on_message(None, None, msg)

        rct.assert_not_called()
        assert "occupancy" not in producer.queues

    def test_validation_failure_dropped(self) -> None:
        sub, _, _, producer = _make()
        msg = _paho_message(
            "gps/ten-1/veh-1/occupancy",
            {"vehicle_id": "veh-1"},  # missing required fields
        )

        with patch(
            "app.services.occupancy_mqtt_subscriber.asyncio.run_coroutine_threadsafe"
        ) as rct:
            sub.on_message(None, None, msg)

        rct.assert_not_called()
        assert "occupancy" not in producer.queues

    def test_valid_dispatches_coroutine(self) -> None:
        sub, _, loop, _ = _make()
        msg = _paho_message("gps/ten-1/veh-1/occupancy", _valid_event())

        future = MagicMock()
        future.add_done_callback = MagicMock()

        with patch(
            "app.services.occupancy_mqtt_subscriber.asyncio.run_coroutine_threadsafe",
            return_value=future,
        ) as rct:
            sub.on_message(None, None, msg)

        rct.assert_called_once()
        coro_arg, loop_arg = rct.call_args.args
        assert loop_arg is loop
        assert "enqueue_occupancy" in getattr(coro_arg, "__qualname__", "")
        future.add_done_callback.assert_called_once()


class TestEnqueueOccupancy:
    async def test_enqueue_publishes_occupancy_message(self) -> None:
        """_enqueue_occupancy wraps the event in an OccupancyMessage
        (with correlation_id + enqueued_at) and publishes to the
        occupancy queue."""
        sub, _, _, producer = _make()
        event = OccupancyEvent.model_validate(_valid_event())

        await sub._enqueue_occupancy(event)

        assert producer.queues[OCCUPANCY_QUEUE].qsize() == 1
        raw = producer.queues[OCCUPANCY_QUEUE].get_nowait()
        parsed = OccupancyMessage.model_validate_json(raw)
        assert parsed.event.vehicle_id == "veh-1"
        assert parsed.event.idempotency_key == "veh-1:stop-1:3"
        assert parsed.correlation_id
        assert parsed.enqueued_at.tzinfo is not None

    async def test_enqueue_generates_unique_correlation_ids(self) -> None:
        sub, _, _, producer = _make()
        event = OccupancyEvent.model_validate(_valid_event())

        await sub._enqueue_occupancy(event)
        await sub._enqueue_occupancy(event)

        raw1 = producer.queues[OCCUPANCY_QUEUE].get_nowait()
        raw2 = producer.queues[OCCUPANCY_QUEUE].get_nowait()
        c1 = OccupancyMessage.model_validate_json(raw1).correlation_id
        c2 = OccupancyMessage.model_validate_json(raw2).correlation_id
        assert c1 != c2

    async def test_enqueue_propagates_publish_failure(self) -> None:
        """If the producer raises, the exception propagates to the done-callback
        (which logs it). No silent swallow here."""

        class _FailingProducer(FakeQueueProducer):
            async def publish(self, queue_name, message):
                raise RuntimeError("broker down")

        sub, _, _, _ = _make(producer=_FailingProducer())
        event = OccupancyEvent.model_validate(_valid_event())

        with pytest.raises(RuntimeError, match="broker down"):
            await sub._enqueue_occupancy(event)
