"""Tests for the atStop field in WS vehicle_update messages.

Restored in the Phase 5.3a follow-up. atStop is populated from the
most recent occupancy_event per vehicle within AT_STOP_LOOKBACK_SECONDS,
gated on current speed <= AT_STOP_SPEED_THRESHOLD_KMH.

The broadcast message is built by _build_vehicle_update_message, which
opens its own session via AsyncSessionLocal (production DB URL). In
tests, that would fail to resolve the Docker hostname `db`. The
patch_tracking_session fixture swaps it for the test `db` session.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.occupancy_event import OccupancyEvent
from app.models.route import RouteStop
from app.websocket.tracking import _build_vehicle_update_message


@pytest.fixture
def patch_tracking_session(monkeypatch, db):
    """Route _build_vehicle_update_message's AsyncSessionLocal to the test db."""

    class _FakeSessionContext:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(
        "app.websocket.tracking.AsyncSessionLocal",
        lambda: _FakeSessionContext(),
    )


def _make_occupancy_event(
    *,
    vehicle,
    stop_id: str,
    age_seconds: float = 0.0,
) -> OccupancyEvent:
    """Build an OccupancyEvent for testing, aged by age_seconds."""
    ts = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return OccupancyEvent(
        tenant_id=vehicle.tenant_id,
        vehicle_id=vehicle.id,
        stop_id=stop_id,
        route_id=vehicle.route_id or "route-x",
        arrival_sequence=1,
        boardings=1,
        alightings=0,
        onboard=1,
        idempotency_key=f"{vehicle.id}:{stop_id}:{ts.timestamp()}",
        position_timestamp=ts,
        service_timestamp=ts,
        revenue_delta=0.0,
    )


async def _attach_stop_to_route(
    db: AsyncSession, route, stop, *, order: int = 0
) -> None:
    db.add(RouteStop(route_id=route.id, stop_id=stop.id, stop_order=order))
    await db.flush()


async def _set_vehicle_state(db: AsyncSession, vehicle, *, speed: int) -> None:
    vehicle.status = "active"
    vehicle.speed = speed
    if vehicle.lat is None:
        vehicle.lat = -1.95
    if vehicle.lng is None:
        vehicle.lng = 30.06
    await db.flush()


def _row_for(message: dict, vehicle_id: str) -> dict | None:
    return next((v for v in message["data"] if v["vehicleId"] == vehicle_id), None)


# ---------------------------------------------------------------------------
# Positive cases
# ---------------------------------------------------------------------------


async def test_at_stop_populated_when_recent_event_and_slow(
    db, tenant, vehicle, route, stop, patch_tracking_session
) -> None:
    await _attach_stop_to_route(db, route, stop, order=0)
    vehicle.route_id = route.id
    await _set_vehicle_state(db, vehicle, speed=0)

    db.add(_make_occupancy_event(vehicle=vehicle, stop_id=stop.id, age_seconds=5))
    await db.commit()

    message = await _build_vehicle_update_message(tenant.id)
    row = _row_for(message, vehicle.id)
    assert row is not None
    assert row["atStop"] == stop.name


async def test_at_stop_uses_most_recent_event(
    db, tenant, vehicle, route, stop, make_stop, patch_tracking_session
) -> None:
    stop_b = await make_stop(tenant_id=tenant.id)

    await _attach_stop_to_route(db, route, stop, order=0)
    await _attach_stop_to_route(db, route, stop_b, order=1)

    vehicle.route_id = route.id
    await _set_vehicle_state(db, vehicle, speed=0)

    db.add(_make_occupancy_event(vehicle=vehicle, stop_id=stop.id, age_seconds=20))
    db.add(_make_occupancy_event(vehicle=vehicle, stop_id=stop_b.id, age_seconds=3))
    await db.commit()

    message = await _build_vehicle_update_message(tenant.id)
    row = _row_for(message, vehicle.id)
    assert row is not None
    assert row["atStop"] == stop_b.name


# ---------------------------------------------------------------------------
# Negative cases
# ---------------------------------------------------------------------------


async def test_at_stop_empty_when_vehicle_moving(
    db, tenant, vehicle, route, stop, patch_tracking_session
) -> None:
    await _attach_stop_to_route(db, route, stop, order=0)
    vehicle.route_id = route.id
    await _set_vehicle_state(
        db, vehicle, speed=settings.AT_STOP_SPEED_THRESHOLD_KMH + 10
    )

    db.add(_make_occupancy_event(vehicle=vehicle, stop_id=stop.id, age_seconds=5))
    await db.commit()

    message = await _build_vehicle_update_message(tenant.id)
    row = _row_for(message, vehicle.id)
    assert row is not None
    assert row["atStop"] == ""


async def test_at_stop_empty_when_event_too_old(
    db, tenant, vehicle, route, stop, patch_tracking_session
) -> None:
    await _attach_stop_to_route(db, route, stop, order=0)
    vehicle.route_id = route.id
    await _set_vehicle_state(db, vehicle, speed=0)

    db.add(
        _make_occupancy_event(
            vehicle=vehicle,
            stop_id=stop.id,
            age_seconds=settings.AT_STOP_LOOKBACK_SECONDS + 30,
        )
    )
    await db.commit()

    message = await _build_vehicle_update_message(tenant.id)
    row = _row_for(message, vehicle.id)
    assert row is not None
    assert row["atStop"] == ""


async def test_at_stop_empty_when_no_events(
    db, tenant, vehicle, route, stop, patch_tracking_session
) -> None:
    await _attach_stop_to_route(db, route, stop, order=0)
    vehicle.route_id = route.id
    await _set_vehicle_state(db, vehicle, speed=0)
    await db.commit()

    message = await _build_vehicle_update_message(tenant.id)
    row = _row_for(message, vehicle.id)
    assert row is not None
    assert row["atStop"] == ""
