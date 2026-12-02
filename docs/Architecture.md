# Smart Public Transport Tracking & Fleet Management – System Architecture

> **Last updated:** 2026-11-11
> This document describes the target system architecture for both the prototype and production system.

---

## 1. System Overview

The **Smart Public Transport Tracking and Fleet Management System** is a multi-tenant B2B SaaS platform providing real-time visibility, operational control, and data-driven analytics for public transport fleet operations. The prototype reference dataset is based in **Kigali, Rwanda**; the system is geography-agnostic and supports any city or country.

The system serves five actors:
- **Superadmin** — platform operator; manages tenant/company accounts and platform-wide analytics
- **Admin** — per-tenant administrator; manages their company's users and configuration
- **Operator** — fleet and driver management within a tenant
- **Dispatcher** — trip scheduling and dispatch within a tenant
- **Passenger** — read-only view of public routes and arrival times

---

## 2. High-Level Architecture

```
┌──────────────────┐       REST / WSS       ┌──────────────────────────────┐
│ Frontend          │◄──────────────────────►│ backend                      │
│ React SPA         │                        │ REST API + WebSocket server  │
└──────────────────┘                        │ MQTT subscribers             │
                                            └───────┬───────────┬──────────┘
                                                    │           │
                                              PostgreSQL       Redis
                                              vehicles,        tenant-scoped
                                              telemetry,       WebSocket pub/sub
                                              occupancy data
                                                    ▲
                                                    │ writes
                                            ┌───────┴────────┐
                                            │ gps-worker      │
                                            │ occupancy-worker│
                                            └───────▲────────┘
                                                    │ consumes
                                            ┌───────┴────────┐
                                            │ RabbitMQ        │
                                            │ positions,      │
                                            │ occupancy,      │
                                            │ *.dlq           │
                                            └───────▲────────┘
                                                    │ publishes
                                            ┌───────┴────────┐
                                            │ backend         │
                                            │ MQTT subscribers│
                                            └───────▲────────┘
                                                    │ subscribes
                    gps/{tenant}/{vehicle}/position │
┌──────────────────┐                         ┌──────┴──────┐
│ gps_service      │── publishes ───────────►│ MQTT broker │◄── publishes ─┐
│ SimulationEngine │                         └──────┬──────┘               │
│ movement, speed, │                                │ consumes              │
│ congestion, fuel │                                ▼                       │
└──────────────────┘                    ┌───────────────────┐              │
                                        │ passenger_service │──────────────┘
                                        │ arrival detection,│ gps/{tenant}/{vehicle}/occupancy
                                        │ boarding/alighting│
                                        └───────────────────┘
```

---

## 3. Frontend Architecture

**Type:** Single-Page Application (SPA)
**Framework:** React 18 + TypeScript + Vite

### Component Hierarchy
```
App (RouterProvider)
└── ProtectedRoute
    └── MainLayout
        ├── TopNavigationBar
        ├── SidebarNavigation
        └── <Page> (one of 13 module pages)
            ├── PageHeader
            ├── FilterControlPanel
            ├── DataVisualization (Recharts / Leaflet)
            └── DataTable / List
```

### Key Design Decisions
- **Client-side routing** via React Router v7 (`createBrowserRouter`).
- **Auth state** managed globally through `AuthContext` (React Context API + localStorage token storage).
- **Real-time updates** consumed via a WebSocket hook that feeds vehicle location state.
- **Mock data layer** (`lib/mock-data.ts`) enables the prototype to function without a live backend.
- **Map rendering** via React-Leaflet (OpenStreetMap tiles, no API key required).

### Frontend Module Map
| Module | Route | Components |
|---|---|---|
| Dashboard | `/` | KPI cards, fleet summary chart, alert feed |
| Vehicle Tracking | `/tracking` | Live Leaflet map, vehicle detail panel |
| Fleet Management | `/fleet` | VehicleTable, status badges, add/edit forms |
| Route Management | `/routes` | RouteTable, stop list, route map overlay |
| Arrival Times | `/arrivals` | Stop selector, ETA list, delay indicators |
| Passenger App | `/passenger` | Simplified route/stop view for passengers |
| Dispatch | `/dispatch` | Unassigned trips queue, driver assignment panel |
| Drivers | `/drivers` | DriverList, assignment status, certifications |
| Maintenance | `/maintenance` | MaintenanceLog, scheduled/in-progress/completed |
| Analytics | `/analytics` | Line/bar charts: on-time %, delays, revenue |
| Alerts | `/alerts` | Alert feed, severity filter, acknowledge action |
| Administration | `/admin` | User management, role assignment |
| Security | `/security` | Access control and audit log |

---

## 4. Backend Architecture

**Type:** REST API + WebSocket Server
**Framework:** FastAPI (Python 3.11+)

### Layered Architecture (per feature)
```
Router (HTTP / WS endpoint)
  └── Depends(get_db, get_current_user, require_role)
      └── Service (business logic)
          └── Repository / SQLAlchemy ORM Query
              └── PostgreSQL
```

### Core Modules
| Module | Responsibility |
|---|---|
| `core/config.py` | Environment-based configuration via pydantic-settings |
| `core/database.py` | async SQLAlchemy engine and session management |
| `core/security.py` | JWT creation/verification, bcrypt password hashing |
| `core/dependencies.py` | Reusable FastAPI `Depends()` functions |
| `models/` | ORM table definitions (SQLAlchemy 2.x Mapped API) |
| `schemas/` | Pydantic v2 request/response schemas |
| `routers/` | HTTP route definitions — thin, delegate to services |
| `services/` | Business logic, transaction management, cross-entity coordination |
| `websocket/` | Real-time vehicle position broadcasting |

### API Surface
```
POST   /auth/login              → returns access + refresh tokens
POST   /auth/refresh            → rotate refresh token
POST   /auth/logout

GET    /api/v1/users            (admin only)
POST   /api/v1/users            (admin only)
GET    /api/v1/users/{id}
PATCH  /api/v1/users/{id}

GET    /api/v1/vehicles
POST   /api/v1/vehicles
GET    /api/v1/vehicles/{id}
GET    /api/v1/vehicles/{id}/latest-arrival-sequence
PATCH  /api/v1/vehicles/{id}
DELETE /api/v1/vehicles/{id}

GET    /api/v1/routes
POST   /api/v1/routes
GET    /api/v1/routes/{id}
PATCH  /api/v1/routes/{id}
DELETE /api/v1/routes/{id}

GET    /api/v1/trips
POST   /api/v1/trips
GET    /api/v1/trips/{id}
PATCH  /api/v1/trips/{id}

GET    /api/v1/drivers
POST   /api/v1/drivers
GET    /api/v1/drivers/{id}
PATCH  /api/v1/drivers/{id}

GET    /api/v1/maintenance
POST   /api/v1/maintenance
GET    /api/v1/maintenance/{id}
PATCH  /api/v1/maintenance/{id}

GET    /api/v1/alerts
POST   /api/v1/alerts/{id}/acknowledge

GET    /api/v1/analytics?from=&to=

GET    /api/v1/passengers       (superadmin or universal passenger-service token)

Cross-service (universal token)
GET    /api/v1/service/whoami
GET    /api/v1/service/routes/{id}
GET    /api/v1/service/vehicles
GET    /api/v1/service/vehicles/{id}
GET    /api/v1/service/vehicles/{id}/latest-arrival-sequence

WS     /ws/tracking             → real-time vehicle positions (JWT-authenticated)
```

---

## 5. Database Architecture

**Primary DB:** PostgreSQL 15+
**ORM:** SQLAlchemy 2.x with Alembic migrations
**Dev/Test DB:** SQLite (in-memory for unit tests)

### Entity Relationship Diagram (ERD)
```
tenants                                  ← TOP-LEVEL: one row per customer company
 ├── id (PK, UUID, prefix: ten-)
 ├── name
 ├── contact_email
 ├── is_active (BOOLEAN DEFAULT TRUE)
 └── created_at, updated_at

users
 ├── id (PK, UUID)
 ├── tenant_id (FK → tenants, nullable for superadmin)
 ├── email (UNIQUE)
 ├── password_hash
 ├── full_name
 ├── role ENUM('superadmin','admin','operator','dispatcher','passenger')
 ├── phone
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

vehicles
 ├── id (PK, UUID, prefix: veh-)
 ├── tenant_id (FK → tenants)            ← MANDATORY on all operational tables
 ├── registration_number
 ├── model, capacity
 ├── status ENUM('active','idle','maintenance','offline')
 ├── lat, lng (current location)
 ├── speed, heading, fuel
 ├── engine_status ENUM('good','warning','critical')
 ├── route_id (FK → routes, nullable)
 ├── driver_id (FK → drivers, nullable)
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

routes
 ├── id (PK, UUID, prefix: route-)
 ├── tenant_id (FK → tenants)
 ├── name, number
 ├── distance, duration
 ├── is_active
 ├── color
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

stops
 ├── id (PK, UUID)
 ├── tenant_id (FK → tenants)
 ├── name
 ├── lat, lng
 ├── order
 └── is_deleted (BOOLEAN DEFAULT FALSE)

route_stops (junction)
 ├── route_id (FK → routes)
 ├── stop_id (FK → stops)
 └── stop_order

drivers
 ├── id (PK, UUID, prefix: drv-)
 ├── tenant_id (FK → tenants)
 ├── name, license_number
 ├── phone, rating, total_trips
 ├── status ENUM('available','on-trip','off-duty')
 ├── vehicle_id (FK → vehicles, nullable)
 ├── certification_expiry
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

trips
 ├── id (PK, UUID, prefix: trip-)
 ├── tenant_id (FK → tenants)
 ├── vehicle_id (FK → vehicles)
 ├── route_id (FK → routes)
 ├── driver_id (FK → drivers)
 ├── scheduled_start, actual_start
 ├── scheduled_end, actual_end
 ├── status ENUM('scheduled','active','completed','cancelled')
 ├── passengers, delay
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

maintenance_records
 ├── id (PK, UUID)
 ├── tenant_id (FK → tenants)
 ├── vehicle_id (FK → vehicles)
 ├── type ENUM('routine','repair','inspection')
 ├── description, scheduled_date, completed_date
 ├── cost, status, next_due
 ├── is_deleted (BOOLEAN DEFAULT FALSE)
 └── created_at, updated_at

alerts
 ├── id (PK, UUID)
 ├── tenant_id (FK → tenants)
 ├── type ENUM('delay','breakdown','maintenance','geofence','speeding','info')
 ├── severity ENUM('low','medium','high','critical')
 ├── title, message
 ├── vehicle_id (FK → vehicles, nullable)
 ├── driver_id (FK → drivers, nullable)
 ├── is_acknowledged (BOOLEAN DEFAULT FALSE)
 └── created_at

audit_logs                               ← Immutable. Never soft-delete or update.
 ├── id (PK, UUID)
 ├── tenant_id (FK → tenants, nullable for superadmin actions)
 ├── user_id (FK → users)
 ├── entity_type (VARCHAR — e.g. 'Vehicle', 'Driver')
 ├── entity_id (UUID)
 ├── action_type ENUM('create','update','soft_delete','login','impersonate')
 ├── metadata (JSONB — stores before/after diff or context)
 └── created_at

occupancy_events                         ← Append-only events from passenger_service.
 ├── id (PK, UUID, prefix: occ-)
 ├── tenant_id (FK → tenants), vehicle_id (FK → vehicles)
 ├── stop_id, route_id, arrival_sequence
 ├── boardings, alightings, onboard
 ├── idempotency_key (UNIQUE)
 ├── position_timestamp, service_timestamp, revenue_delta
 └── created_at, updated_at

boarding_passenger_events                ← Per-passenger children of occupancy_events.
 ├── id (PK, UUID, prefix: bpe-)
 ├── occupancy_event_id (FK → occupancy_events)
 ├── passenger_id (FK → users, nullable)
 ├── event_type ENUM('boarded','alighted')
 └── created_at

boarding_records                         ← Read-only legacy; writer removed in Phase 8;
                                          /api/v1/boardings still serves historical rows.

analytics                                ← Daily tenant aggregation.
 ├── id (PK, UUID, prefix: analytics-)
 ├── tenant_id (FK → tenants), date
 ├── total_fuel_consumption, total_revenue
 └── created_at

service_tokens                           ← Machine-to-machine authentication tokens.
 ├── id (PK, UUID, prefix: stk-)
 ├── tenant_id (FK → tenants, nullable for universal tokens)
 ├── name, token_prefix, token_hash (UNIQUE), scopes
 ├── is_active
 └── created_at, last_used_at

── INDEXES (Required) ──────────────────────────────────
 idx_vehicles_tenant_id
 idx_routes_tenant_id
 idx_trips_tenant_id
 idx_drivers_tenant_id
 idx_alerts_tenant_id
 idx_audit_logs_tenant_id
 idx_vehicles_status
 idx_trips_status
 idx_alerts_is_acknowledged
```

---

## 6. Real-Time Architecture

```
gps_service
  SimulationEngine (movement, speed, congestion, fuel; ~5 s tick)
        │ publishes gps/{tenant}/{vehicle}/position
        ▼
     MQTT broker ─────────────► passenger_service
        │                        detects stop arrivals and simulates boarding/alighting
        │                        │ publishes gps/{tenant}/{vehicle}/occupancy
        ▼                        ▼
GPSMQTTSubscriber          OccupancyMQTTSubscriber
        │                        │
        │ publishes              │ publishes
        ▼                        ▼
positions queue  ────────►  occupancy queue        (RabbitMQ)
        │                        │
        │ consumed by            │ consumed by
        ▼                        ▼
gps-worker                 occupancy-worker
        │                        │ process_gps_update / idempotent record()
        │                        │
        ▼                        ▼
vehicles lat/lng/speed/    occupancy_events + boarding_passenger_events;
heading/fuel + telemetry   vehicles.current_occupancy; analytics revenue;
                           capacity alert
        │                        │
        │  on max retries        │  on max retries
        ▼                        ▼
positions.dlq              occupancy.dlq  (poison messages, inspectable via
                          scripts.inspect_dlq)
        └──────────────┬───────────────┘
                       ▼
        Occupancy worker also publishes the post-commit
        vehicle_occupancy_updated event to Redis
                       │
                       ▼
        Redis pub/sub: vehicle_updates:{tenant_id}
                       │
                       ▼
        tenant-scoped WebSocket clients
```

- `gps_service` publishes vehicle positions about every **5 seconds**; the backend is a consumer and does not simulate vehicle or passenger state.
- Each tenant's vehicles are broadcast exclusively on their own Redis channel.
- A `superadmin` may subscribe to `vehicle_updates:all` for platform-wide monitoring (disabled in prototype).
- Occupancy inserts also emit a `vehicle_occupancy_updated` message after commit; duplicate MQTT deliveries do not produce an additional client message.

---

## 7. Authentication Flow

```
1. Client: POST /auth/login { email, password }
2. Server: verify password hash → issue JWT (15 min) + refresh token (7 days, stored in DB)
3. Server: set refresh token in HttpOnly cookie; return JWT in response body
4. Client: stores JWT in memory (not localStorage); attaches as Bearer header
5. Client: when JWT expires → POST /auth/refresh (cookie sent automatically)
6. Server: validates refresh token → issues new JWT + rotates refresh token
7. Logout: POST /auth/logout → server invalidates refresh token in DB
```

---

## 8. Security Architecture

| Layer | Mechanism |
|---|---|
| Transport | HTTPS (TLS 1.2+) enforced by Nginx |
| Authentication | JWT (HS256) + HttpOnly refresh cookie |
| Authorization | Role-based access control (RBAC) via FastAPI `Depends` |
| Input Validation | Pydantic v2 schemas on all endpoints |
| SQL Injection | SQLAlchemy ORM parameterized queries only |
| XSS | React's default JSX escaping; no `dangerouslySetInnerHTML` |
| CORS | Origin whitelist via FastAPI `CORSMiddleware` |
| Rate Limiting | Nginx `limit_req` for public endpoints |

---

## 9. Deployment Architecture

### Development
```
Frontend:  npm run dev (Vite dev server, port 5173)
Backend:   uvicorn main:app --reload (port 8000)
Database:  PostgreSQL (Docker or local)
Cache:     Redis (Docker)
```

### Production (Recommended)
```
Frontend:  Vite build → static files served by Nginx
Backend:   Gunicorn + Uvicorn workers (4 workers)
Database:  Managed PostgreSQL (e.g., AWS RDS, Render, Supabase)
Cache:     Managed Redis (e.g., Upstash, Redis Cloud)
Proxy:     Nginx (TLS termination, static files, API proxy)
CI/CD:     GitHub Actions → Docker image build → container deployment
```

### Docker Compose (Development Convenience)
```yaml
services:
  frontend:    # Vite dev server
  backend:     # FastAPI + uvicorn
  gps_service: # vehicle simulation and MQTT position publisher
  passenger_service: # passenger simulation and MQTT occupancy publisher
  db:          # postgres:15
  redis:       # redis:7
  mqtt:        # Eclipse Mosquitto broker
  nginx:       # reverse proxy (optional in dev)
```

---

## 10. Scalability Considerations

| Concern | Strategy |
|---|---|
| High vehicle count | Redis pub/sub fan-out; WebSocket connection pooling |
| Analytics queries | Pre-aggregated daily summaries; Redis cache (60s TTL) |
| API throughput | Async FastAPI + uvicorn workers; connection pooling (asyncpg) |
| Horizontal scaling | Stateless API workers; shared Redis for WebSocket state |
| Database load | Read replicas for analytics queries; indexes on hot columns |

---

## 11. Service Split Rationale

`gps_service` owns vehicle movement, speed, congestion, and fuel simulation, while `passenger_service` owns stop-arrival detection and passenger boarding/alighting. Separating these concerns lets each service scale and evolve independently, and leaves the backend as a pure consumer of MQTT events plus the authoritative REST, persistence, alerting, and WebSocket layer.

---

## 12. Known Gaps after Phase 5



The Phase 5 plan premise that low-fuel and delay alerts were retired was incorrect: both remain active in `gps_handler.process_gps_update`, alongside speeding and breakdown alerts. Capacity alerts are triggered by `occupancy_service.record`.

| Alert type | Current trigger path |
|---|---|
| Low fuel | `gps_handler.process_gps_update` on transition below the 15% fuel threshold |
| Delay | `gps_handler.process_gps_update` on each position update via `alert_service.auto_generate` |
| Speeding | `gps_handler.process_gps_update` when GPS speed exceeds its threshold |
| Breakdown | `gps_handler.process_gps_update` when `engine_status` is `critical` |
| Capacity | `occupancy_service.record` when onboard occupancy reaches the configured threshold |

### Low-fuel alert message is generic

When fuel crosses below `settings.LOW_FUEL_THRESHOLD`, `gps_handler`
fires `auto_generate(db, tenant_id, "maintenance", vehicle.id)`. The
alert appears with the generic "Maintenance Due" title and message
rather than a fuel-specific one, because `Alert.type` is a Postgres
enum (`alert_type_enum`) and adding a new `"low_fuel"` value requires
an `ALTER TYPE` migration with no clean downgrade path.

The alert **does** fire correctly and dedupes per vehicle. The
operational signal is intact. Cosmetic mismatch only.

---

## 13. Known Limitations

- Restart caveats remain: route-position and tracking state includes per-process in-memory caches and state, so a restart can discard transient state. Startup reconciliation handles orphaned trips, but does not make the transient state durable.
- `completed_loops` is maintained by the backend's `route_tracking_service._handle_loop_complete` when it observes a route wrap from position-derived tracking. `gps_service`'s `SimulationEngine` has no completed-loop counter.

## 14. Distributed Systems Behavior

This section documents the asynchronous processing layer added in Phases 0–7
of the Distributed Systems Implementation Plan: RabbitMQ as a durable buffer
between MQTT ingestion and database writes, retry with a DLQ, and the
eventual-consistency model that results.

### 14.1 The async pipeline

Before this layer, every GPS position was processed synchronously inside the
MQTT callback: parse → validate → 3–5 DB round-trips → commit. A slow or
stalled database blocked the MQTT consumer, and at QoS 1 the broker's buffer
grew until events dropped.

After this layer, the flow is:

gps_service ──MQTT──▶ backend subscriber ──publish──▶ RabbitMQ "positions"
│
▼
gps-worker (pull)
│
▼
PostgreSQL


The subscriber validates and publishes in microseconds; the worker does the
DB writes. The two run in separate processes and scale independently.

### 14.2 Pull model, not push

The worker consumes with `queue.get(timeout=1.0)` in a loop — the **pull
model** (`basic.get`), not the **push model** (`basic.consume`). Observable
consequences:

| Command | Result | Why |
|---|---|---|
| `rabbitmqctl list_queues` | `consumers=0` for `positions` | `basic.get` is not a consumer subscription |
| `rabbitmqctl list_consumers` | empty | same |
| `rabbitmqctl list_connections` | worker connection visible (`user=spt`, `state=running`) | the AMQP connection *is* there |

This is expected, not a fault. The pull model is one-message-at-a-time by
construction, which satisfies the "don't flood one worker" intent of
`prefetch_count=1` without a broker-dispatched consumer. The push model
would make the consumer visible and give fair dispatch across many workers;
it is not required at current scale and is a candidate Phase 5 refinement.

### 14.3 Shutdown behavior

| Signal | Command | In-flight message | Queue depth after |
|---|---|---|---|
| SIGTERM | `docker compose stop gps-worker` | **Completes** (handler finishes, ACK sent), then the consumer's loop exits on `stop.is_set()` | 0 (drained) |
| SIGKILL | `docker compose kill gps-worker` | **UnACKed** — the broker redelivers it to the next consumer | the in-flight message is requeued |

`docker compose kill` is an at-least-once redelivery test, not a
graceful-shutdown test. The graceful path is `docker compose stop`.

### 14.4 Duplicate delivery is possible

At-least-once delivery means a message can be processed more than once:

1. **Retry re-publish + ACK** (Task 2.3): on handler failure, the consumer
   re-publishes with an incremented `x-retry-count` header and then ACKs the
   original. If the ACK fails after a successful publish (e.g. connection
   drops mid-ACK), the original is redelivered *and* the re-published copy
   exists — two deliveries.
2. **SIGKILL mid-handler**: if the handler committed the DB transaction but
   the ACK had not been sent when the process died, the broker redelivers on
   restart and the handler runs again.

For **positions**, a duplicate `telemetry` row is therefore possible — the
insert is not idempotent. For **occupancy** (Phase 3), `occupancy_service.record`
uses `ON CONFLICT (idempotency_key) DO NOTHING`, so retries are safe. The
position path will be addressed in Phase 5 (exactly-once verification); the
candidate fix is a unique constraint on `telemetry (vehicle_id, timestamp)`
with conflict-skip on insert.

### 14.5 Retry and dead-letter routing

Each queue carries an `x-retry-count` header. On handler failure the consumer:

- `x-retry-count < WORKER_MAX_RETRIES` (default 3): re-publish with the
  header incremented, then ACK the original. Publish-before-ACK preserves
  at-least-once delivery if the re-publish fails.
- `x-retry-count >= WORKER_MAX_RETRIES`: drop (`reject(requeue=False)`).
  Phase 4 replaces the drop with a publish to `{queue_name}.dlq` with an
  envelope `{original, error, attempts}`.

### 14.6 Startup retry

`gps_worker.run()` retries every `WORKER_STARTUP_RETRY_SECONDS` (default 5s)
if RabbitMQ is unreachable at startup, rather than crash-looping under
`restart: unless-stopped`. Visible in the logs as
`Broker unavailable (...); retrying in 5s` followed by
`RabbitMQ consumer started`.

### 14.7 Eventual consistency

The read API (`GET /vehicles/{id}`, the WebSocket broadcast) reflects the
most recently **written** position, not the most recently **received**. The
typical lag between MQTT receipt and DB write is < 100ms; under load it can
spike. The frontend's 5s WebSocket broadcast interval already tolerates
this — no client code change was needed.

### 14.8 Worker scaling

Both worker services scale horizontally:

    docker compose up -d --scale gps-worker=3 --scale occupancy-worker=3

With the pull model (§14.2), N workers on one queue are **N competing
pullers** — the broker does not dispatch; each worker's `queue.get()` loop
polls independently. This gives correct load distribution at demo
throughput (verified: 3 gps-workers, 12 consecutive messages, 4 per worker,
0 duplicated correlation_ids). At high throughput, the push model
(`basic.consume` with `prefetch_count`) provides broker-side fair dispatch
and is a Phase 5+ refinement.

**Verifying the scaled state:**

| Check | Command | Expected |
|---|---|---|
| Containers | `docker compose ps gps-worker occupancy-worker` | 3 each, all `(healthy)` |
| Connections | `rabbitmqctl list_connections user state` | 7 `spt running` (1 backend + 3 gps + 3 occupancy) |
| Drain | `rabbitmqctl list_queues name messages` | `positions`/`occupancy` near 0 |
| Distribution | `docker compose logs gps-worker --tail 20 \| Select-String "Processed position"` | all three container prefixes, distinct correlation_ids |

**Caveat:** `rabbitmqctl list_consumers` and `list_queues`'s consumer-count
column will show **0** for both queues. This is expected for the pull model —
`basic.get` does not register a consumer subscription (§14.2). Connections
(`list_connections`) are the right signal, not consumers.

**Log accumulation caveat:** `docker compose logs gps-worker | Select-String
"RabbitMQ consumer started" | Measure-Object` counts lines across the
container's entire lifetime, including restarts. A worker restarted 5 times
logs the line 5 times. Use per-container prefixes (`gps-worker-1 | ...`) to
distinguish current workers from history.

**To scale back:**

    docker compose up -d --scale gps-worker=1 --scale occupancy-worker=1

### 14.9 Exactly-once verification under scaling

**Methodology.** Both worker services scaled to 3 replicas. The FastAPI backend
(the MQTT subscriber / producer side) was stopped so the only source of
`positions` messages was the test burst — this isolates the measurement from
the live `gps_service` simulator (~1.6 msg/s). A one-shot container from the
backend image (`docker compose run --rm backend python -m
scripts.publish_test_positions --count 1000`) published 1000 unique position
messages. The 3 gps-workers drained them. `COUNT(*)` on `telemetry` was
recorded before and after; a duplicate query grouped by
`(tenant_id, vehicle_id, timestamp)` over the burst window.

**Result.** Delta = 1,000 rows (700,744 → 701,744), 0 duplicates. All 1000
messages processed exactly once.

**Scope of the guarantee.** This verifies the **normal path**: every message
published once, delivered once, processed once, ACKed once. It does not
verify exactly-once under failure. At-least-once delivery means a message
can be processed twice when:

1. The retry re-publish + ACK sequence has a publish success followed by an
   ACK failure (§14.4) — the original is redelivered *and* the retry copy
   exists, so both are processed.
2. A worker is SIGKILLed after committing the DB transaction but before the
   ACK (§14.4) — the broker redelivers on restart, and the handler runs again.

The `telemetry` table currently has a **non-unique** index on
`(tenant_id, vehicle_id, timestamp)` — no unique constraint. So a duplicate
delivery produces a duplicate row. A pre-existing duplicate in the table
(`ten-demo-001 / veh-006 / 2026-11-23T08:49:05Z`) is evidence that this gap
is reachable — it dates from the 36k-message backlog drain (a worker
restart mid-drain), not from the normal path.

**Known gap / planned fix.** Add a unique constraint on
`(tenant_id, vehicle_id, timestamp)` and change the insert in
`gps_handler.process_gps_update` to `INSERT ... ON CONFLICT DO NOTHING`,
mirroring `occupancy_service.record`'s idempotency-key pattern. This makes
the position pipeline idempotent under retry and redelivery, closing the gap.
Tracked for Phase 7 (failure-path verification) — see §14.4 and the Phase 5
summary.

### 14.10 Worker failure recovery

**Mechanism.** RabbitMQ holds unACKed messages until the consumer ACKs. If a
worker dies (SIGKILL, crash, container kill) with an in-flight message, that
message is returned to the queue and redelivered to another worker (or to the
restarted one). Since the handler commits the DB transaction *before* ACK
(§14.4), the possible outcomes are:

- committed and ACKed → message gone, row exists (no loss);
- committed but not ACKed → redelivered → handler runs again → duplicate row
  (at-least-once, §14.4), no loss;
- not committed, not ACKed → redelivered → handler runs again → one row
  (the first attempt rolled back), no loss.

A message is lost only if the ACK is sent before the commit — not the case here.

**Methodology.** With the backend (MQTT subscriber) stopped to isolate from
live traffic, 3 gps-workers running, and the `positions` queue drained:
publish 1000 unique position messages, immediately `docker kill` the
`gps-worker-3` container, let the two survivors drain the queue to 0, then
restart the killed worker (`docker start gps-worker-3`) and confirm all three
are healthy.

**Result.** Baseline 702,769 → 703,769 telemetry rows after the run. Delta =
exactly 1,000, zero duplicate `(tenant_id, vehicle_id, timestamp)` tuples,
queue drained to 0. The kill landed between messages (worker idle at the
instant of SIGKILL), so no in-flight message was at risk; the two survivors
completed the burst and the restarted worker rejoined healthy. No message lost.

**Scope.** This verifies the no-loss property of the failure-recovery
mechanism for a kill between messages. A kill *mid-handler* (after commit,
before ACK) would produce one duplicate row — the at-least-once case
documented in §14.4, not a loss. The `telemetry` table's lack of a unique
constraint (§14.9) means that duplicate would persist; the planned fix
(unique constraint + `ON CONFLICT DO NOTHING`) closes it.

### 14.11 Consistency model

The read API is **eventually consistent** with MQTT ingestion. `GET
/vehicles/{id}` (and the WebSocket `vehicle_update` broadcast) reflects the
most recently **written** position, not the most recently **received** one.
Between the moment a position arrives on MQTT and the moment it is visible
via the API, there is a window during which the two disagree.

**Pipeline stages and where lag accrues:**

1. **MQTT receipt → publish to `positions`** (backend subscriber):
   sub-millisecond. The subscriber validates and calls
   `queue_producer.publish`; it does not touch the DB.
2. **`positions` queue → worker pull** (gps-worker): bounded by the worker's
   `queue.get(timeout=1.0)` poll and the queue depth. At steady state
   (producer and consumer rates matched) the queue is near-empty and pickup
   is near-instant. Under backlog, the newest message waits behind older
   ones — lag grows linearly with queue depth.
3. **Handler + commit** (gps-worker): ~5–15 ms per message
   (`process_gps_update`: vehicle lookup, update, telemetry insert, alert
   queries).
4. **Read API** (backend): reads the DB; reflects the last committed write.

**Typical lag: < 100 ms** end-to-end at the demo's ~1.6 msg/s with a healthy
worker. **Under backlog:** can spike. During the 36k-message backlog incident
(a worker was wedged for ~6 hours), the API reflected progressively staler
state — up to ~6 hours behind at the peak — until the queue drained
(~6 minutes at 3 workers).

**What this means for clients:**

- **The 5-second WebSocket broadcast interval already tolerates the lag.** A
  <100 ms write lag is invisible against a 5 s refresh. No client code change
  is needed.
- **The `vehicle_update` message's `timestamp` is the position's MQTT
  timestamp, not the write time.** A client that needs to know "how fresh is
  this" compares `timestamp` to `now()` — that difference is the end-to-end
  lag plus the source's own ~5 s tick. It is *not* a write-time indicator;
  two updates with the same `timestamp` and different write times would look
  identical.
- **Read-your-writes is not guaranteed.** If a client writes and immediately
  reads, the read may reflect the old state. Today clients are readers only
  (the sole writer is the MQTT pipeline), so this is not a live concern; a
  future client-write path (e.g. a dispatcher editing vehicle metadata) would
  need to account for the write-then-read lag.

**Why not strong consistency?** The queue decouples ingestion from
persistence by design (§14.1). Making the API strongly consistent would
require the subscriber to block on the DB write — the pre-Phase-2 behavior
that reintroduced the MQTT-consumer stall the queue was built to eliminate.

**Why the floor isn't zero:** the worker's `queue.get(timeout=1.0)` poll
means a message that arrives just after a `get` timed out waits up to ~1 s
before the next poll. At the demo's ~1.6 msg/s this rarely bites (the next
message arrives before the 1 s window elapses), but it's the reason "typical
<100 ms" is not "always <100 ms."


## 15. End-to-End Verification

### 15.1 Normal path (cold start)

`docker compose down && docker compose up -d --build` brings up all nine
services; `docker compose ps` reports `db`, `redis`, `rabbitmq`, `backend`,
`gps-worker`, and `occupancy-worker` healthy (and `mqtt`, `gps_service`,
`passenger_service` up) within ~25 seconds.

Within ~30 seconds of the backend reporting healthy:

- `rabbitmqctl list_queues name messages` shows `positions` and `occupancy`
  at 0, both `.dlq` queues at 0 — the workers drain faster than the
  ~1.8 msg/s producer (3 vehicles × 1 position / 5 s).
- `docker compose logs backend` shows `Enqueued GPS update for vehicle ...`
  with correlation_ids, and `Enqueued occupancy ...` on stop arrivals.
- `docker compose logs gps-worker` shows a `Processed position for vehicle
  ...` line for every enqueued correlation_id.
- `docker compose logs occupancy-worker` shows `Processed occupancy ...
  inserted=True` matching the enqueued occupancy key.

The read API (`GET /api/v1/vehicles`) is auth-gated (401 without a bearer
token); the DB is the source of truth for the write path, and the
exactly-once / no-loss properties are verified in §14.9 and §14.10. This
section verifies the cold-start smoke path: all services up, pipeline
flowing, queues draining.

### 15.2 Failure path

Two failure modes were tested: DB down (the worker can't write) and worker
down (nothing consumes). They exercise different parts of the pipeline and
have different characteristics.

#### (a) DB down — retries absorb a transient outage

With the DB stopped, 50 test messages were published (plus ~24 live messages
accumulated during the outage). The worker's `process_gps_update` raised
`gaierror` on each attempt (Docker's DNS can't resolve `db` while the
container is stopped). Each failed attempt logged `Handler failed on positions
(attempt N/3); re-publishing with x-retry-count=N`. Each attempt took ~8 s
(the DNS resolver's timeout), and with `prefetch_count=1` the worker cycles
through the queue one message at a time — so retries are naturally spaced by
the other messages ahead of them.

The `positions` queue grew to 74 (50 test + 24 live) during the ~60 s outage.
When the DB returned, the retries succeeded, the queue drained to 0, and
**no message was lost and none reached the DLQ**. The 50 test messages were
each processed exactly once (`e2e-7.2b-` grep: 50).

**Why no DLQ avalanche:** a message only exhausts `max_retries` if it cycles
3 times before the DB returns. With `prefetch_count=1` and a non-trivial queue
depth, the worker retries message #1, re-publishes it, moves to message #2,
etc. — so each message's 3 retries span `3 × (queue_length × per-attempt)`,
not `3 × per-attempt`. During a 60 s outage with 50+ messages in flight, no
single message cycled 3 times. The failure path is robust for realistic
outages.

**Residual risk:** a *long* outage with a *short* queue — e.g. the DB down for
minutes with only 2–3 messages in flight — would exhaust each message's
retries (`3 × 8 s = 24 s`) and DLQ them. The natural spacing is a de facto
backoff, but it depends on the resolver's timeout and the queue depth, not on
a designed policy. An explicit `WORKER_RETRY_BACKOFF_SECONDS` would make it
deliberate. Tracked as a candidate follow-up.

#### (b) Worker down — the queue buffers

With `gps-worker` stopped and the DB up, 50 test messages were published. The
backend kept enqueueing live positions (the MQTT subscriber is unaffected by
the worker's absence — that's the point of the queue). `positions` grew from
~0 to 203 (50 test + ~153 live over ~85 s). Nothing consumed; nothing was
lost.

On `docker compose start gps-worker`, the worker drained all 203 messages in
under 5 s. The 50 test messages were each processed exactly once
(`e2e-7.2b-worker-` grep: 50). Telemetry delta: 224 (50 test + 174 live that
accumulated during the downtime and drained on restart).

**This is the queue's primary purpose:** decoupling ingestion from
consumption. Worker downtime causes latency (messages wait), not loss. The
queue depth is the buffer; its size is bounded only by RabbitMQ's memory and
the `rabbitmq_data` volume.

#### Summary

| Failure | Messages wait in | Retry path | DLQ? | Loss? |
|---|---|---|---|---|
| DB down (~60 s) | `positions` (retried) | `gaierror` → x-retry-count 1→2→3 | no | no (50/50) |
| Worker down (~85 s) | `positions` (unconsumed) | not exercised | no | no (50/50) |

The residual risk (long outage + short queue → DLQ) is a candidate for an
explicit retry backoff. Everything else is handled by the existing design.

### 15.3 Dead-letter queue (real production queues)

With the real `positions` queue and the real `positions.dlq` (not a test
queue), a malformed body was published directly to `positions`, bypassing the
subscriber's validation:

    {"not": "a valid position"}

The worker's `_handle` called `PositionMessage.model_validate(body)`, which
raised `ValidationError` (4 errors: `position`/`correlation_id`/`enqueued_at`
missing, `not` extra-forbidden). The consumer retried 3 times
(`x-retry-count` 1→2→3, ~40 ms per attempt — validation fails instantly, no
DNS timeout), then routed the message to `positions.dlq` as a `DLQEnvelope`:

    attempts=3  ValidationError: 4 validation errors for PositionMessage
    position: Field required
    correlation_id: Field required
    enqueued_at: Field required
    not: Extra inputs are not permitted

`python -m scripts.inspect_dlq positions` listed it (index #1, timestamp,
attempts, full error). `--replay 1` republished the original body to
`positions` (stripping `x-retry-count`) and ACKed the DLQ copy. The replayed
message failed validation 3 more times and re-DLQ'd — replay restores the
retry budget but does not fix a permanently invalid message. That is the
intended behavior: a human must fix the producer or purge the message, not
expect replay to succeed.

No telemetry rows were added (the poison message never reaches
`process_gps_update`).

---

## 16. Possible Future Phases

The distributed-systems implementation (async pipeline, retries, DLQs,
scaling, eventual consistency) is complete and verified (§14–§15). What
remains is **breadth**, not depth: extensions that are valid engineering but
do not make the system meaningfully *more distributed*. They are listed here
as the architecture's possible directions, not as defects.

### 16.1 Caching layer

A read-through cache (Redis) in front of the read API — vehicle state,
route/stop lookups, analytics aggregates — would cut Postgres read load and
API latency. The existing Redis instance (already used for WebSocket pub/sub)
is the natural home. This is a classic performance/breadth step; it does not
change the consistency model (§14.11) — cached reads would be stale by the
TTL, an additional (bounded) lag on top of the write-path lag.

### 16.2 Observability

Metrics (Prometheus), structured logs (`structlog`), and tracing (OpenTelemetry)
would make the pipeline observable in production. The single most valuable
metric is **queue depth** — the 36k-message backlog (§14.10) was invisible
because nothing watched it. This is operability, not distributed-systems
depth, but it is the highest-value breadth item.

### 16.3 MCP / agent integration

Exposing the fleet data and control surface via the Model Context Protocol
(MCP) would let an LLM agent query vehicles, routes, and trips, and (with
guardrails) trigger actions like acknowledging alerts. This is an
integration layer, not a distributed-systems concern — the queue, workers,
and consistency model are unaffected.

### 16.4 Push model / fair dispatch

Switching `RabbitMQConsumer` from the pull model (`queue.get()`) to the push
model (`basic.consume` + `prefetch_count`) would give broker-side fair
dispatch across N workers — relevant at high throughput, not at this scale
(§14.2, §14.8). A targeted upgrade, not a new concept.

### 16.5 Multi-region / multi-broker

Running RabbitMQ as a cluster with mirrored queues, and the workers in
multiple regions, would add geographic resilience. This is the one item that
*is* a distributed-systems extension (consensus, partition tolerance,
cross-region latency) — but it's a large jump in operational complexity for a
demo-scale system.
