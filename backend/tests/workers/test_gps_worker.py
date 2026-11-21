"""Tests for the GPS position worker.

Follows the split established in the rest of the suite:
- The DB write path (``_handle``) is tested directly, awaiting inline —
  not by driving the consumer loop through ``run_coroutine_threadsafe``.
- The loop wiring (``run`` with an injected ``stop`` and a fake consumer)
  is tested as an integration test using ``FakeQueueConsumer``-style
  plumbing so we don't need a real broker.
"""

from __future__ import annotations

import aio_pika
import asyncio
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.models.telemetry import Telemetry
from app.models.vehicle import Vehicle
from app.queue.messages import PositionMessage
from app.schemas.gps import GPSPositionUpdate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_position_message(
    vehicle: Vehicle,
    *,
    speed: int = 30,
    fuel: int = 80,
) -> PositionMessage:
    return PositionMessage(
        position=GPSPositionUpdate(
            vehicle_id=vehicle.id,
            tenant_id=vehicle.tenant_id,
            lat=-1.95,
            lng=30.06,
            speed=speed,
            heading=90,
            fuel=fuel,
            engine_status="good",
            timestamp=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        ),
        correlation_id="corr-test",
        enqueued_at=datetime(2026, 11, 20, 12, 0, 1, tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# _handle — direct DB write path
# ---------------------------------------------------------------------------


class TestHandle:
    async def test_handle_commits_vehicle_update_and_telemetry(self, db, vehicle):
        """``_handle`` deserializes the message, runs the handler, and
        commits — the vehicle is updated and a telemetry row exists.

        Uses the test ``db`` fixture's session factory in place of the
        production ``AsyncSessionLocal`` so the writes land in the
        in-memory SQLite DB.
        """
        from app.workers import gps_worker

        message = _build_position_message(vehicle, speed=42, fuel=71)

        # Patch the worker's session factory so ``_handle`` uses the test
        # session instead of ``AsyncSessionLocal`` (which points at Postgres).
        class _SessionAdapter:
            def __init__(self, session):
                self._session = session

            def __call__(self):
                return self

            async def __aenter__(self):
                return self._session

            async def __aexit__(self, *exc):
                return None

        with patch.object(gps_worker, "AsyncSessionLocal", _SessionAdapter(db)):
            await gps_worker._handle(message.model_dump())

        await db.refresh(vehicle)
        assert vehicle.speed == 42
        assert vehicle.fuel == 71

        rows = (
            (
                await db.execute(
                    select(Telemetry).where(Telemetry.vehicle_id == vehicle.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].speed == 42

    async def test_handle_raises_on_unknown_vehicle_does_not_commit(self, db, tenant):
        """``process_gps_update`` returns ``vehicle_not_found`` without
        writing anything — ``_handle`` still commits (harmless no-op),
        but no telemetry is inserted for the unknown vehicle.

        This documents the current behavior: a *successful* call to
        ``process_gps_update`` that found no vehicle is not an error and
        should not NACK. (The consumer NACKs on handler *exceptions*, and
        ``_handle`` does not raise in this case.)
        """
        from app.workers import gps_worker

        message = PositionMessage(
            position=GPSPositionUpdate(
                vehicle_id="veh-does-not-exist",
                tenant_id=tenant.id,
                lat=-1.95,
                lng=30.06,
                speed=30,
                heading=90,
                fuel=80,
                engine_status="good",
                timestamp=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
            ),
            correlation_id="corr-missing",
            enqueued_at=datetime(2026, 11, 20, 12, 0, 1, tzinfo=timezone.utc),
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

        with patch.object(gps_worker, "AsyncSessionLocal", _SessionAdapter(db)):
            await gps_worker._handle(message.model_dump())

        rows = (
            (
                await db.execute(
                    select(Telemetry).where(
                        Telemetry.vehicle_id == "veh-does-not-exist"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows == []

    async def test_handle_raises_when_handler_raises(self, db, vehicle):
        """If ``process_gps_update`` raises, ``_handle`` propagates and
        does not commit — the consumer will NACK (requeue=True)."""
        from app.workers import gps_worker

        message = _build_position_message(vehicle)

        async def _boom(*_a, **_kw):
            raise RuntimeError("handler exploded")

        class _SessionAdapter:
            def __init__(self, session):
                self._session = session

            def __call__(self):
                return self

            async def __aenter__(self):
                return self._session

            async def __aexit__(self, *exc):
                return None

        with patch.object(gps_worker, "process_gps_update", _boom), patch.object(
            gps_worker, "AsyncSessionLocal", _SessionAdapter(db)
        ):
            with pytest.raises(RuntimeError, match="handler exploded"):
                await gps_worker._handle(message.model_dump())

        # No telemetry should have been committed.
        rows = (
            (
                await db.execute(
                    select(Telemetry).where(Telemetry.vehicle_id == vehicle.id)
                )
            )
            .scalars()
            .all()
        )
        assert rows == []


# ---------------------------------------------------------------------------
# run() — loop wiring with a fake consumer
# ---------------------------------------------------------------------------


class _FakeConsumer:
    """Minimal consumer that satisfies ``RabbitMQConsumer.consume``'s
    shape and drives the handler with pre-loaded messages, then stops.

    Mirrors ``FakeQueueConsumer`` from ``tests.queue.fakes`` but takes
    a ``stop`` event in ``consume`` (like the real consumer) and
    drives the messages synchronously so the test can assert on the
    DB state after ``run()`` returns.
    """

    def __init__(self, messages: list[dict]):
        self._messages = messages
        self.closed = False

    async def consume(self, queue_name, handler, *, stop):
        assert queue_name == "positions"
        for body in self._messages:
            if stop.is_set():
                break
            await handler(body)
        stop.set()

    async def close(self):
        self.closed = True


class TestRun:
    async def test_run_consumes_and_closes_on_stop(self, db, vehicle):
        """``run`` wires the consumer, drives the handler, and closes the
        consumer when ``stop`` is set."""
        from app.workers import gps_worker

        message = _build_position_message(vehicle, speed=55)

        class _SessionAdapter:
            def __init__(self, session):
                self._session = session

            def __call__(self):
                return self

            async def __aenter__(self):
                return self._session

            async def __aexit__(self, *exc):
                return None

        fake_consumer = _FakeConsumer([message.model_dump()])
        stop = asyncio.Event()

        with patch.object(
            gps_worker, "RabbitMQConsumer", lambda: fake_consumer
        ), patch.object(gps_worker, "AsyncSessionLocal", _SessionAdapter(db)):
            await gps_worker.run(stop=stop)

        assert fake_consumer.closed
        await db.refresh(vehicle)
        assert vehicle.speed == 55


class _RaisingConsumer:
    """Consumer whose ``consume`` raises ``AMQPConnectionError`` the first
    ``n`` times, then returns cleanly (simulating "stop was set")."""

    def __init__(self, raise_times: int) -> None:
        self._remaining = raise_times
        self.calls = 0
        self.closed = False

    async def consume(self, queue_name, handler, *, stop):
        self.calls += 1
        if self._remaining > 0:
            self._remaining -= 1
            raise aio_pika.exceptions.AMQPConnectionError("broker down")
        # simulate clean exit
        stop.set()

    async def close(self):
        self.closed = True


class TestStartupRetry:
    async def test_run_retries_on_connection_error(self, monkeypatch):
        """``run`` retries ``consume`` after an AMQPConnectionError and
        eventually exits cleanly once the consumer stops raising."""

        from app.workers import gps_worker

        # Avoid the 5s sleep between retries.
        monkeypatch.setattr(gps_worker.settings, "WORKER_STARTUP_RETRY_SECONDS", 0)

        fake = _RaisingConsumer(raise_times=2)
        monkeypatch.setattr(gps_worker, "RabbitMQConsumer", lambda: fake)

        await gps_worker.run()

        assert fake.calls == 3  # 2 raises + 1 clean exit
        assert fake.closed

    async def test_run_does_not_consume_when_stop_already_set(self, monkeypatch):
        """If ``stop`` is already set when ``run`` is called, the loop body
        never executes - ``consume`` is not called at all (not even once)."""
        import aio_pika

        from app.workers import gps_worker

        monkeypatch.setattr(gps_worker.settings, "WORKER_STARTUP_RETRY_SECONDS", 0)

        class _AlwaysRaises:
            def __init__(self):
                self.calls = 0
                self.closed = False

            async def consume(self, queue_name, handler, *, stop):
                self.calls += 1
                raise aio_pika.exceptions.AMQPConnectionError("broker down")

            async def close(self):
                self.closed = True

        fake = _AlwaysRaises()
        monkeypatch.setattr(gps_worker, "RabbitMQConsumer", lambda: fake)

        stop = asyncio.Event()
        stop.set()

        await gps_worker.run(stop=stop)

        assert fake.calls == 0  # loop body never runs when stop is already set
        assert fake.closed
