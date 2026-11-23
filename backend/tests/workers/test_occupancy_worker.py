"""Tests for the occupancy worker.

Follows the gps_worker test split: DB+record path is tested via ``_handle``;
the loop wiring is tested via ``run`` with an injected fake consumer. The
WebSocket broadcast is asserted via a patched ``manager.publish_to_tenant``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import aio_pika
import pytest

from app.models.vehicle import Vehicle
from app.queue.messages import OccupancyMessage
from app.schemas.occupancy import OccupancyEvent
from app.services.occupancy_service import RecordResult


def _build_occupancy_message(
    vehicle: Vehicle,
    *,
    onboard: int = 10,
) -> OccupancyMessage:
    return OccupancyMessage(
        event=OccupancyEvent(
            vehicle_id=vehicle.id,
            tenant_id=vehicle.tenant_id,
            stop_id="stop-test",
            route_id="route-test",
            onboard=onboard,
            boardings=2,
            alightings=1,
            arrival_sequence=3,
            position_timestamp="2026-11-20T12:00:00+00:00",
            service_timestamp="2026-11-20T12:00:01+00:00",
            idempotency_key=f"{vehicle.id}:stop-test:3",
        ),
        correlation_id="corr-occ-test",
        enqueued_at=datetime(2026, 11, 20, 12, 0, 2, tzinfo=timezone.utc),
    )


class _SessionAdapter:
    def __init__(self, session):
        self._session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return None


class TestHandle:
    async def test_handle_records_and_commits(self, db, vehicle):
        """``_handle`` records the event, commits, and broadcasts (because
        the insert was new)."""
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle, onboard=12)

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker.manager,
            "publish_to_tenant",
            new_callable=AsyncMock,
        ) as publish:
            await occupancy_worker._handle(msg.model_dump())

        await db.refresh(vehicle)
        assert vehicle.current_occupancy == 12
        publish.assert_awaited_once()

    async def test_handle_duplicate_does_not_broadcast(self, db, vehicle):
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle)

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker,
            "record",
            new_callable=AsyncMock,
            return_value=RecordResult(inserted=False, seating_capacity=None),
        ), patch.object(
            occupancy_worker.manager,
            "publish_to_tenant",
            new_callable=AsyncMock,
        ) as publish:
            await occupancy_worker._handle(msg.model_dump())

        publish.assert_not_awaited()

    async def test_handle_broadcast_failure_does_not_raise(self, db, vehicle):
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle, onboard=5)

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker.manager,
            "publish_to_tenant",
            new_callable=AsyncMock,
            side_effect=RuntimeError("redis down"),
        ):
            await occupancy_worker._handle(msg.model_dump())

        await db.refresh(vehicle)
        assert vehicle.current_occupancy == 5

    async def test_handle_record_failure_raises(self, db, vehicle):
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle)

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker,
            "record",
            new_callable=AsyncMock,
            side_effect=RuntimeError("db down"),
        ):
            with pytest.raises(RuntimeError, match="db down"):
                await occupancy_worker._handle(msg.model_dump())


class _FakeConsumer:
    def __init__(self, messages: list[dict]):
        self._messages = messages
        self.closed = False

    async def consume(self, queue_name, handler, *, stop):
        assert queue_name == "occupancy"
        for body in self._messages:
            if stop.is_set():
                break
            await handler(body)
        stop.set()

    async def close(self):
        self.closed = True


class _RaisingConsumer:
    def __init__(self, raise_times: int):
        self._remaining = raise_times
        self.calls = 0
        self.closed = False

    async def consume(self, queue_name, handler, *, stop):
        self.calls += 1
        if self._remaining > 0:
            self._remaining -= 1
            raise aio_pika.exceptions.AMQPConnectionError("broker down")
        stop.set()

    async def close(self):
        self.closed = True


class TestRun:
    async def test_run_consumes_and_closes_on_stop(self, db, vehicle):
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle, onboard=7)
        fake_consumer = _FakeConsumer([msg.model_dump()])
        stop = asyncio.Event()

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker.manager,
            "publish_to_tenant",
            new_callable=AsyncMock,
        ):
            await occupancy_worker.run(stop=stop, consumer=fake_consumer)

        assert fake_consumer.closed
        await db.refresh(vehicle)
        assert vehicle.current_occupancy == 7

    async def test_run_retries_on_connection_error(self, monkeypatch):
        from app.workers import _runner, occupancy_worker

        monkeypatch.setattr(_runner.settings, "WORKER_STARTUP_RETRY_SECONDS", 0)

        fake = _RaisingConsumer(raise_times=2)

        await occupancy_worker.run(consumer=fake)

        assert fake.calls == 3
        assert fake.closed

    async def test_handle_is_idempotent_under_retry(self, db, vehicle):
        """Processing the same message twice (as the retry policy would,
        after a publish-ack failure or a SIGKILL redelivery) inserts one
        occupancy row and broadcasts once — the second delivery is a no-op
        under ON CONFLICT DO NOTHING.

        This is the occupancy-specific guarantee that makes retries safe:
        the GPS worker's telemetry insert is *not* idempotent (flagged for
        Phase 5), but occupancy is.
        """
        from app.workers import occupancy_worker

        msg = _build_occupancy_message(vehicle, onboard=12)

        with patch.object(
            occupancy_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ), patch.object(
            occupancy_worker.manager,
            "publish_to_tenant",
            new_callable=AsyncMock,
        ) as publish:
            await occupancy_worker._handle(msg.model_dump())
            await occupancy_worker._handle(
                msg.model_dump()
            )  # retry: same idempotency_key

        # The vehicle's current_occupancy reflects the single insert.
        await db.refresh(vehicle)
        assert vehicle.current_occupancy == 12

        # Exactly one broadcast — the second delivery found the row already
        # present (inserted=False) and did not broadcast.
        assert publish.await_count == 1
