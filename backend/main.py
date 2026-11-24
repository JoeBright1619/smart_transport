import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from datetime import datetime, timezone

from app.core.config import settings
from app.core.database import engine, AsyncSessionLocal
from app.core.errors import _error_detail
from app.core.mqtt_client import MQTTClient
from app.services.gps_mqtt_subscriber import GPSMQTTSubscriber
from app.services.occupancy_mqtt_subscriber import OccupancyMQTTSubscriber
from app.services.trip_auto_start import auto_start_scheduled_trips
from app.routers import (
    alerts,
    analytics,
    arrivals,
    audit,
    auth,
    boardings,
    drivers,
    maintenance,
    passengers,
    routes,
    stops,
    superadmin,
    trips,
    users,
    vehicles,
    service,
    service_routes,
    service_vehicles,
)
from app.websocket import tracking
from app.queue import queue_producer

logger = logging.getLogger(__name__)

# Root handler so INFO from app.* reaches stdout. Uvicorn configures its
# own loggers but leaves the root bare; without this, `logging.getLogger("app").setLevel(INFO)`
# has no handler to write to and INFO lines are discarded by the lastResort handler.

logging.getLogger("app").setLevel(logging.INFO)


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_error_detail(code, message),
    )


def _apply_cors_headers(request: Request, response: JSONResponse) -> JSONResponse:
    """Echo CORS headers onto a response.

    The catch-all 500 handler runs in Starlette's ServerErrorMiddleware, which sits
    *outside* CORSMiddleware, so its responses would otherwise lack an
    Access-Control-Allow-Origin header — making the browser mislabel a real server
    error as a CORS failure. We add the headers here so genuine 500s surface as 500s.
    """
    origin = request.headers.get("origin")
    if origin and origin in settings.CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    return response


async def _warn_if_db_behind_head() -> None:
    """Log a loud warning if the database schema is behind the code's migration head.

    Schema/migration drift (DB behind ``alembic upgrade head``) causes writes to 500 in
    ways the test suite cannot catch — it builds its schema from the models, not the
    migration chain. This guardrail surfaces the drift at startup instead. It must never
    block startup, so all failures are swallowed with a warning.
    """
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(Path(__file__).parent / "alembic.ini"))
        head = ScriptDirectory.from_config(cfg).get_current_head()
        async with engine.connect() as conn:
            db_rev = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        if db_rev != head:
            logger.warning(
                "DATABASE SCHEMA OUT OF DATE: db is at %r but code expects head %r. "
                "Run 'alembic upgrade head' — writes may return 500 until you do.",
                db_rev,
                head,
            )
    except Exception as exc:  # pragma: no cover - guardrail must never block startup
        logger.warning("Could not verify database migration state: %s", exc)


async def _reconcile_orphaned_trips_on_startup() -> None:
    """Clear orphaned active/scheduled trips left by a prior run so drivers stuck
    on-trip are freed. A restart is exactly when in-memory simulation state was lost,
    so this is the right moment to reconcile. Never blocks startup.
    """
    try:
        from app.core.database import AsyncSessionLocal
        from app.services.trip_reconciliation import reconcile_orphaned_trips

        async with AsyncSessionLocal() as db:
            count = await reconcile_orphaned_trips(db)
            await db.commit()
        if count:
            logger.info("Reconciled %d orphaned trip(s) on startup", count)
    except Exception as exc:  # pragma: no cover - must never block startup
        logger.warning("Orphaned-trip reconciliation failed on startup: %s", exc)


def _is_error_envelope(detail: Any) -> bool:
    return (
        isinstance(detail, dict)
        and detail.get("data") is None
        and detail.get("meta") is None
        and isinstance(detail.get("error"), dict)
        and isinstance(detail["error"].get("code"), str)
        and isinstance(detail["error"].get("message"), str)
    )


async def _auto_start_loop(stop_event: asyncio.Event) -> None:
    """Periodically activate scheduled trips whose time has come.

    Replaces the auto-start cycle that used to run inside the deleted
    vehicle simulation loop (gps_service Phase 5, Task 5.2). 5s interval
    matches the old TICK_SECONDS.
    """
    while not stop_event.is_set():
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            try:
                await auto_start_scheduled_trips(db, now)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.warning("Auto-start cycle failed", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    uvicorn_logger = logging.getLogger("uvicorn.error")
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)

    if uvicorn_logger.handlers:
        # uvicorn has installed its handlers — reuse them.
        app_logger.handlers = uvicorn_logger.handlers
        app_logger.propagate = False
    else:
        # uvicorn hasn't configured yet (e.g. under gunicorn or a bare
        # asyncio.run in tests). Fall back to a basic StreamHandler so
        # app.* logs are not silently dropped.
        if not app_logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)-5s [%(name)s] %(message)s")
            )
            app_logger.addHandler(handler)
            app_logger.propagate = False

    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))

    loop = asyncio.get_running_loop()

    mqtt_client = MQTTClient()
    gps_subscriber = GPSMQTTSubscriber(mqtt_client, loop, producer=queue_producer)
    occupancy_subscriber = OccupancyMQTTSubscriber(
        mqtt_client, loop, producer=queue_producer
    )

    mqtt_client.connect()
    # GPS subscriber sets the fallback on_message handler; occupancy
    # subscriber registers a topic-filter callback via
    # message_callback_add. Both share one paho client.
    gps_subscriber.start()
    occupancy_subscriber.start()

    await _warn_if_db_behind_head()
    await _reconcile_orphaned_trips_on_startup()

    # Start the auto-start loop (replaces the simulation_runner cycle).
    auto_start_stop = asyncio.Event()
    auto_start_task = asyncio.create_task(_auto_start_loop(auto_start_stop))

    try:
        yield
    finally:
        # Disconnecting the shared paho client drops both subscriptions.
        mqtt_client.disconnect()
        auto_start_stop.set()
        try:
            await asyncio.wait_for(auto_start_task, timeout=5.0)
        except asyncio.TimeoutError:
            auto_start_task.cancel()
            with suppress(asyncio.CancelledError):
                await auto_start_task
        # Close the queue producer if it ever connected.
        await queue_producer.close()
        await engine.dispose()


_TAGS_METADATA = [
    {
        "name": "auth",
        "description": "Registration, login, token refresh, and logout.",
    },
    {
        "name": "users",
        "description": "Manage users within a tenant. Admins can invite and remove members.",
    },
    {
        "name": "vehicles",
        "description": "Fleet vehicle registry — create, track status, and retire buses.",
    },
    {
        "name": "routes",
        "description": "Bus routes with ordered stops. Routes are shared across all authenticated roles.",
    },
    {
        "name": "drivers",
        "description": "Driver profiles, licence/certification tracking, and status management.",
    },
    {
        "name": "trips",
        "description": "Trip scheduling and lifecycle (scheduled → active → completed/cancelled).",
    },
    {
        "name": "alerts",
        "description": "System-generated alerts for vehicles and routes. Supports acknowledgement.",
    },
    {
        "name": "maintenance",
        "description": "Vehicle maintenance records — schedule, track, and complete service jobs.",
    },
    {
        "name": "analytics",
        "description": "Aggregated fleet KPIs and daily breakdown for a configurable date window.",
    },
    {
        "name": "arrivals",
        "description": "Real-time ETA estimates for active vehicles approaching a stop.",
    },
    {
        "name": "superadmin",
        "description": "Platform-level management: tenant suspension, impersonation, and global analytics.",
    },
]


def create_app() -> FastAPI:
    app = FastAPI(
        title="Smart Transport API",
        version="0.1.0",
        description=(
            "Multi-tenant public-transport management platform. "
            "Covers fleet, drivers, routes, trips, maintenance, real-time tracking, "
            "alerts, and analytics."
        ),
        openapi_tags=_TAGS_METADATA,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.CORS_ORIGINS),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(passengers.router)
    app.include_router(boardings.router)
    app.include_router(vehicles.router)
    app.include_router(routes.router)
    app.include_router(stops.router)
    app.include_router(trips.router)
    app.include_router(drivers.router)
    app.include_router(maintenance.router)
    app.include_router(alerts.router)
    app.include_router(analytics.router)
    app.include_router(arrivals.router)
    app.include_router(audit.router)
    app.include_router(superadmin.router, prefix="/superadmin")
    app.include_router(tracking.router)
    app.include_router(service.router)
    app.include_router(service_routes.router)
    app.include_router(service_vehicles.router)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request,
        exc: HTTPException,
    ) -> JSONResponse:
        if _is_error_envelope(exc.detail):
            return JSONResponse(status_code=exc.status_code, content=exc.detail)

        message = exc.detail if isinstance(exc.detail, str) else "HTTP error"
        return _error_response(exc.status_code, "HTTP_ERROR", message)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "Request validation failed",
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        message = str(exc) if settings.DEBUG else "Internal server error"
        return _apply_cors_headers(
            request,
            _error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "INTERNAL_SERVER_ERROR",
                message,
            ),
        )

    return app


app = create_app()
