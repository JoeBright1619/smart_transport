"""Integration tests: GPS position handler → database writes.

Distinct from test_gps_mqtt_subscriber.py, which mocks the async handler
to test message routing (JSON parsing, schema validation, dispatch).
These tests exercise the real gps_handler.process_gps_update against the
test database — vehicle updates, telemetry insert, alert firing.

Calling process_gps_update directly (rather than driving on_message →
run_coroutine_threadsafe) keeps the tests deterministic: the coroutine is
awaited inline instead of scheduled onto the loop via a thread-safe bridge,
which pytest-asyncio + the in-memory engine can't await reliably.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.alert import Alert
from app.models.telemetry import Telemetry
from app.models.vehicle import Vehicle
from app.schemas.gps import GPSPositionUpdate
from app.services.gps_handler import (
    LOW_FUEL_THRESHOLD,
    process_gps_update,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gps_payload(
    vehicle: Vehicle,
    *,
    lat: float = -1.95,
    lng: float = 30.06,
    speed: int = 20,
    heading: int = 90,
    fuel: int = 75,
    engine_status: str = "good",
    timestamp: datetime | None = None,
) -> GPSPositionUpdate:
    """Build a valid GPSPositionUpdate for a vehicle fixture."""
    return GPSPositionUpdate(
        vehicle_id=vehicle.id,
        tenant_id=vehicle.tenant_id,
        lat=lat,
        lng=lng,
        speed=speed,
        heading=heading,
        fuel=fuel,
        engine_status=engine_status,
        timestamp=timestamp or datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


async def test_position_updates_vehicle_and_creates_telemetry(db, vehicle) -> None:
    """Valid position → vehicle fields updated, one telemetry row inserted."""
    result = await process_gps_update(db, _gps_payload(vehicle))
    await db.commit()

    assert result["status"] == "processed"
    assert result["vehicle_id"] == vehicle.id

    await db.refresh(vehicle)
    assert vehicle.lat == pytest.approx(-1.95)
    assert vehicle.lng == pytest.approx(30.06)
    assert vehicle.speed == 20
    assert vehicle.heading == 90
    assert vehicle.fuel == 75
    assert vehicle.engine_status == "good"

    telemetry = (
        (await db.execute(select(Telemetry).where(Telemetry.vehicle_id == vehicle.id)))
        .scalars()
        .all()
    )
    assert len(telemetry) == 1
    assert telemetry[0].lat == pytest.approx(-1.95)
    assert telemetry[0].lng == pytest.approx(30.06)
    assert telemetry[0].speed == 20
    assert telemetry[0].heading == 90


async def test_multiple_positions_create_multiple_telemetry_rows(db, vehicle) -> None:
    """Each position update produces its own telemetry row."""
    for i in range(3):
        await process_gps_update(
            db,
            _gps_payload(vehicle, lat=-1.95 + 0.001 * i, speed=10 + i),
        )
    await db.commit()

    rows = (
        (await db.execute(select(Telemetry).where(Telemetry.vehicle_id == vehicle.id)))
        .scalars()
        .all()
    )
    assert len(rows) == 3
    # Newest update is the vehicle's final position
    await db.refresh(vehicle)
    assert vehicle.speed == 12


# ---------------------------------------------------------------------------
# Unknown vehicle
# ---------------------------------------------------------------------------


async def test_unknown_vehicle_is_skipped(db, tenant) -> None:
    """Position for unknown vehicle: status=vehicle_not_found, no DB writes."""
    payload = GPSPositionUpdate(
        vehicle_id="veh-does-not-exist",
        tenant_id=tenant.id,
        lat=-1.95,
        lng=30.06,
        speed=20,
        heading=90,
        fuel=75,
        engine_status="good",
        timestamp=datetime.now(timezone.utc),
    )

    result = await process_gps_update(db, payload)
    await db.commit()

    assert result["status"] == "vehicle_not_found"

    # No telemetry rows written for the unknown vehicle
    rows = (
        (
            await db.execute(
                select(Telemetry).where(Telemetry.vehicle_id == "veh-does-not-exist")
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


async def test_low_fuel_triggers_maintenance_alert(db, vehicle) -> None:
    """Fuel crossing below LOW_FUEL_THRESHOLD fires a maintenance alert."""
    vehicle.fuel = LOW_FUEL_THRESHOLD + 5  # just above
    await db.flush()

    await process_gps_update(db, _gps_payload(vehicle, fuel=LOW_FUEL_THRESHOLD - 1))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "maintenance",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(alerts) == 1


async def test_low_fuel_alert_deduped_while_unacknowledged(db, vehicle) -> None:
    """A second fuel drop does not create a duplicate unacknowledged alert.

    auto_generate() suppresses new alerts when an unacknowledged alert of
    the same type already exists for the vehicle (see alert_service).
    """
    vehicle.fuel = LOW_FUEL_THRESHOLD + 5
    await db.flush()

    # First crossing
    await process_gps_update(db, _gps_payload(vehicle, fuel=LOW_FUEL_THRESHOLD - 1))
    await db.commit()

    # Bounce above then below again — new crossing, but alert already open
    await process_gps_update(db, _gps_payload(vehicle, fuel=LOW_FUEL_THRESHOLD + 5))
    await db.commit()
    await process_gps_update(db, _gps_payload(vehicle, fuel=LOW_FUEL_THRESHOLD - 2))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "maintenance",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(alerts) == 1


async def test_speeding_triggers_alert(db, vehicle) -> None:
    """Speed > SPEEDING_THRESHOLD_KMH (80) fires a speeding alert."""
    await process_gps_update(db, _gps_payload(vehicle, speed=81))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "speeding",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(alerts) == 1


async def test_speeding_alert_not_fired_at_threshold(db, vehicle) -> None:
    """Speed exactly at SPEEDING_THRESHOLD_KMH does NOT fire (must exceed)."""
    await process_gps_update(db, _gps_payload(vehicle, speed=80))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "speeding",
                )
            )
        )
        .scalars()
        .all()
    )
    assert alerts == []


async def test_breakdown_triggers_alert(db, vehicle) -> None:
    """engine_status='critical' fires a breakdown alert."""
    await process_gps_update(db, _gps_payload(vehicle, engine_status="critical"))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "breakdown",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(alerts) == 1


async def test_delay_alert_fires_when_trip_is_behind(
    db, vehicle, route, driver_user, make_trip
) -> None:
    """An active trip with delay > threshold fires a delay alert."""

    trip = await make_trip(
        vehicle_id=vehicle.id,
        tenant_id=vehicle.tenant_id,
        route_id=route.id,
        driver_id=driver_user.id,
        status="active",
    )
    trip.delay = 15
    await db.flush()

    await process_gps_update(db, _gps_payload(vehicle))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "delay",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(alerts) == 1


async def test_delay_alert_not_fired_when_trip_on_time(
    db, vehicle, route, driver_user, make_trip
) -> None:
    """An active trip with delay <= threshold does not fire a delay alert."""
    trip = await make_trip(
        vehicle_id=vehicle.id,
        tenant_id=vehicle.tenant_id,
        route_id=route.id,
        driver_id=driver_user.id,
        status="active",
    )
    trip.delay = 2  # under the 5-minute threshold
    await db.flush()

    await process_gps_update(db, _gps_payload(vehicle))
    await db.commit()

    alerts = (
        (
            await db.execute(
                select(Alert).where(
                    Alert.vehicle_id == vehicle.id,
                    Alert.type == "delay",
                )
            )
        )
        .scalars()
        .all()
    )
    assert alerts == []


async def test_position_for_wrong_tenant_skipped(db, vehicle, make_tenant):
    """Vehicle in tenant A, position claims tenant B → vehicle_not_found."""
    other_tenant = await make_tenant()
    payload = GPSPositionUpdate(
        vehicle_id=vehicle.id,  # real vehicle
        tenant_id=other_tenant.id,  # wrong tenant
        lat=-1.95,
        lng=30.06,
        speed=20,
        heading=90,
        fuel=75,
        engine_status="good",
        timestamp=datetime.now(timezone.utc),
    )
    result = await process_gps_update(db, payload)
    assert result["status"] == "vehicle_not_found"
