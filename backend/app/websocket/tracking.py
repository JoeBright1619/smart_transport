from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jose import JWTError
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import decode_access_token
from app.models.tenant import Tenant
from app.models.user import User
from app.models.vehicle import Vehicle
from app.models.occupancy_event import OccupancyEvent
from app.websocket.manager import manager
from app.services.route_progress import (
    compute_progress_pct,
    get_next_stop_name,
    get_stops_cached,
)

router = APIRouter()
logger = logging.getLogger(__name__)

TRACKING_REJECT_CODE = 4001
BROADCAST_INTERVAL_SECONDS = 5

_broadcast_tasks: dict[str, asyncio.Task[None]] = {}
_broadcast_lock = asyncio.Lock()


async def _authenticate_tracking_connection(websocket: WebSocket) -> str | None:
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=TRACKING_REJECT_CODE)
        return None

    try:
        payload = decode_access_token(token)
    except JWTError:
        await websocket.close(code=TRACKING_REJECT_CODE)
        return None

    user_id = payload.get("userId")
    tenant_id = payload.get("tenantId")
    role = payload.get("role")
    if not user_id or not tenant_id or not role:
        await websocket.close(code=TRACKING_REJECT_CODE)
        return None

    async with AsyncSessionLocal() as db:
        user = await db.scalar(
            select(User).where(
                User.id == user_id,
                User.tenant_id == tenant_id,
                User.role == role,
                User.is_deleted.is_(False),
            )
        )
        tenant = await db.get(Tenant, tenant_id)

    if user is None or tenant is None or not tenant.is_active:
        await websocket.close(code=TRACKING_REJECT_CODE)
        return None

    return tenant_id


@router.websocket("/ws/tracking")
async def tracking_websocket(websocket: WebSocket) -> None:
    tenant_id = await _authenticate_tracking_connection(websocket)
    if tenant_id is None:
        return

    await manager.connect(websocket, tenant_id)
    await _ensure_broadcast_loop(tenant_id)

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(websocket, tenant_id)
        await _stop_broadcast_loop_if_idle(tenant_id)


async def _ensure_broadcast_loop(tenant_id: str) -> None:
    async with _broadcast_lock:
        task = _broadcast_tasks.get(tenant_id)
        if task is not None and not task.done():
            return

        _broadcast_tasks[tenant_id] = asyncio.create_task(_broadcast_loop(tenant_id))


async def _stop_broadcast_loop_if_idle(tenant_id: str) -> None:
    async with _broadcast_lock:
        if manager.active_connections.get(tenant_id):
            return

        task = _broadcast_tasks.pop(tenant_id, None)
        if task is not None:
            task.cancel()


async def _broadcast_loop(tenant_id: str) -> None:
    try:
        while True:
            try:
                message = await _build_vehicle_update_message(tenant_id)
                await _publish_vehicle_update(tenant_id, message)
            except Exception:
                logger.warning(
                    "Vehicle tracking broadcast cycle failed for tenant %s",
                    tenant_id,
                    exc_info=True,
                )

            await asyncio.sleep(BROADCAST_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        raise


async def _build_vehicle_update_message(tenant_id: str) -> dict[str, Any]:
    timestamp = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        vehicles = (
            await db.scalars(
                select(Vehicle).where(
                    Vehicle.tenant_id == tenant_id,
                    Vehicle.is_deleted.is_(False),
                    Vehicle.status == "active",
                    Vehicle.lat.is_not(None),
                    Vehicle.lng.is_not(None),
                )
            )
        ).all()

        # One query for the most recent occupancy_event per vehicle within
        # the lookback window. Populates the atStop field: the vehicle is
        # considered "at a stop" if a recent event exists AND the vehicle
        # is currently slow/stopped. This mirrors the pre-Phase-5
        # route_simulation state (at_stop_name during dwell) without the
        # in-memory sim state.
        lookback = timestamp - timedelta(seconds=settings.AT_STOP_LOOKBACK_SECONDS)
        recent_events = (
            await db.execute(
                select(
                    OccupancyEvent.vehicle_id,
                    OccupancyEvent.stop_id,
                )
                .where(
                    OccupancyEvent.tenant_id == tenant_id,
                    OccupancyEvent.position_timestamp >= lookback,
                )
                .order_by(
                    OccupancyEvent.vehicle_id,
                    OccupancyEvent.position_timestamp.desc(),
                )
            )
        ).all()

        # Take the most recent event per vehicle (the ORDER BY makes the
        # first row per vehicle the newest; the dict preserves that).
        last_stop_by_vehicle: dict[str, str] = {}
        for vid, sid in recent_events:
            if vid not in last_stop_by_vehicle:
                last_stop_by_vehicle[vid] = sid

        vehicle_data = []
        for vehicle in vehicles:
            stops = (
                await get_stops_cached(db, vehicle.route_id) if vehicle.route_id else []
            )
            current_occupancy = int(vehicle.current_occupancy)

            # atStop: populated only when a recent occupancy_event exists
            # AND the vehicle is currently slow/stopped. A vehicle that
            # arrived recently but has since driven away shows nothing.
            at_stop_name = ""
            at_stop_id = last_stop_by_vehicle.get(vehicle.id)
            speed = vehicle.speed or 0
            if at_stop_id and speed <= settings.AT_STOP_SPEED_THRESHOLD_KMH and stops:
                stops_by_id = {s.id: s.name for s in stops}
                at_stop_name = stops_by_id.get(at_stop_id, "")

            vehicle_data.append(
                {
                    "vehicleId": vehicle.id,
                    "lat": vehicle.lat,
                    "lng": vehicle.lng,
                    "speed": speed,
                    "heading": vehicle.heading or 0,
                    "fuel": round(vehicle.fuel or 100),
                    "engineStatus": vehicle.engine_status,
                    "timestamp": timestamp.isoformat(),
                    "nextStopName": get_next_stop_name(vehicle, stops),
                    "progressPct": compute_progress_pct(vehicle, stops) if stops else 0,
                    "atStop": at_stop_name,
                    "currentOccupancy": current_occupancy,
                    "seatingCapacity": vehicle.seating_capacity,
                    "remainingSeats": max(
                        0, vehicle.seating_capacity - current_occupancy
                    ),
                }
            )

        return {"type": "vehicle_update", "data": vehicle_data}


async def _publish_vehicle_update(tenant_id: str, message: dict[str, Any]) -> None:
    await manager.publish_to_tenant(tenant_id, message)
