# Development Setup Guide

> **Purpose:** Step-by-step instructions to get the full stack running locally.
> Covers: prerequisites, environment files, the Docker stack, migrations, seed
> data, RabbitMQ, tests, and troubleshooting.
>
> **Supported path is Docker.** The stack runs seven services under
> `docker compose`. A short "Native development" section at the end covers the
> backend-only workflow if you need it, but the Docker path is what the
> README, CI, and the distributed-systems verification steps assume.

---

## Prerequisites

| Tool | Version | Install |
|---|---|---|
| Docker Desktop | Latest | [docker.com](https://docker.com/products/docker-desktop) |
| Git | Any | [git-scm.com](https://git-scm.com) |
| Node.js | 18+ | [nodejs.org](https://nodejs.org) — only if you are working on the frontend |
| Python | 3.11+ | [python.org](https://python.org) — only if you are doing native backend development |

---

## 1. Clone the Repository

```bash
git clone <repo-url>
cd smart_transport
```

All commands below are run **from the repository root** unless stated otherwise.

---

## 2. The Stack at a Glance

`docker-compose.yml` runs seven services:

| Service | Image | Port(s) | Purpose |
|---|---|---|---|
| `db` | `postgres:15` | `5432` | Primary datastore |
| `redis` | `redis:7-alpine` | `6379` | Cache + WebSocket pub/sub |
| `mqtt` | `eclipse-mosquitto:2` | `1883`, `9001` (WS) | Event transport between services |
| `rabbitmq` | `rabbitmq:3-management` | `5672` (AMQP), `15672` (UI) | Async work queue (positions, occupancy) |
| `backend` | built from `backend/Dockerfile` | `8000` | FastAPI app, REST + WebSocket, MQTT subscribers |
| `gps_service` | built from `gps_service/Dockerfile` | `8001` | Simulates bus positions → MQTT |
| `passenger_service` | built from `passenger_service/Dockerfile` | `8002` | Derives occupancy → MQTT |
| `gps-worker` | built from `backend/Dockerfile` (`target: worker`) | — | Consumes `positions` from RabbitMQ; writes vehicle/telemetry/alerts |
| `occupancy-worker` | built from `backend/Dockerfile` (`target: worker`) | — | Consumes `occupancy`; writes occupancy, broadcasts `vehicle_occupancy_updated` |

`backend` waits for `db`, `redis`, and `rabbitmq` to report `healthy`, and for
`mqtt` to be `started`, before it boots. The two simulation services wait for
`backend` to be `healthy`.

---

## 3. Environment Files

Two `.env` files are involved, and they serve **different** purposes. Both
must exist before `docker compose up` succeeds.

> Both files contain secrets and **must be gitignored**. Verify with
> `git check-ignore .env backend/.env` — it should print both paths.

### 3a. Repo-root `.env` — Compose interpolation

Compose reads `${...}` references in `docker-compose.yml` from this file.
Currently it only needs the GPS service token, which is shared by `backend`,
`gps_service`, and `passenger_service`:

```env
GPS_SERVICE_TOKEN=stk_live_<paste-your-token>
GPS_SERVICE_TENANT_ID=ten-demo-001
```

If `GPS_SERVICE_TOKEN` is empty, the backend still boots but the two
simulation services will fail their backend auth calls.

### 3b. `backend/.env` — application config

`backend/app/core/config.py` loads `backend/.env` via `pydantic-settings`.
The file must provide every setting that has **no default** in `Settings`:
`SECRET_KEY`, `CORS_ORIGINS`, `DATABASE_URL`, `REDIS_URL`.

Template (values shown are safe local-dev defaults):

```env
DEBUG=false
SECRET_KEY=dev-secret-key-change-in-production-32chars
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=15
REFRESH_TOKEN_EXPIRE_DAYS=7
CORS_ORIGINS=http://localhost:5173

# Host `db` is the Compose service name. Use `localhost` only for native dev.
DATABASE_URL=postgresql+asyncpg://transport:transport@db:5432/transport_db

# Overridden by docker-compose.yml to redis://redis:6379/0 in Docker.
# Use redis://localhost:6379/0 only for native dev.
REDIS_URL=redis://redis:6379/0

# Shared with the repo-root .env; the backend accepts this token as the
# GPS service identity (maps to GPS_SERVICE_TENANT_ID below).
GPS_SERVICE_TOKEN=stk_live_<paste-your-token>
GPS_SERVICE_TENANT_ID=ten-demo-001

# Optional: email. Leave EMAIL_BACKEND=console to skip SMTP entirely.
EMAIL_BACKEND=console
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM_NAME=Smart Transport

# RabbitMQ (see section 7). Overridden by docker-compose.yml in Docker.
RABBITMQ_URL=amqp://spt:spt@localhost:5672/
```

**Why two files?** `docker-compose.yml` interpolates `${GPS_SERVICE_TOKEN}`
from the repo-root `.env` and injects `environment:` values into containers;
`backend/.env` is read by the app itself. Some variables appear in both.
Inside Docker, Compose's `environment:` wins over `backend/.env` — so the
`DATABASE_URL` host `db` and `REDIS_URL` host `redis` (or `localhost`, only
when running natively) are correct in both modes.

---

## 4. Start the Stack

```bash
docker compose up -d
```
This starts nine services: the three services from §2's table, plus
gps-worker and occupancy-worker. The workers are ordinary containers —
docker compose ps shows them alongside the rest. docker compose logs gps-worker (or occupancy-worker) streams their output.
Wait for `backend` and `rabbitmq` to report `healthy`:

```bash
docker compose ps
```

Expected: all seven services `Up`, with `backend`, `db`, `redis`, and
`rabbitmq` marked `(healthy)`.

| Endpoint | URL |
|---|---|
| API | `http://localhost:8000` |
| API docs (Swagger) | `http://localhost:8000/docs` |
| GPS service | `http://localhost:8001/status` |
| Passenger service | `http://localhost:8002/status` |
| RabbitMQ management UI | `http://localhost:15672` |
| PostgreSQL | `localhost:5432` |
| Redis | `localhost:6379` |
| MQTT | `localhost:1883` (WebSocket: `localhost:9001`) |

---

## 5. Migrations and Seed Data

Always run these **inside the container** — running them from the host will
connect to your local Postgres, not the Compose one.

```bash
docker compose exec backend alembic upgrade head
docker compose exec backend python -m app.core.seed
```

The seed prints progress lines and ends with `[seed] Done.` It creates the
demo tenant, users, routes, stops, drivers, vehicles, trips, historical
analytics, maintenance records, and alerts. Re-running is safe (idempotent).

> `alembic.ini` hardcodes a placeholder `sqlalchemy.url`, but `alembic/env.py`
> overrides it from `settings.DATABASE_URL` at runtime — so the container's
> `DATABASE_URL` (from `backend/.env`) is what migrations actually use. Do not
> edit `alembic.ini` to point at a real database.

---

## 6. Run the Frontend

```bash
cd frontend
npm install
npm run dev
```

Frontend runs at `http://localhost:5173` and points at
`http://localhost:8000` + `ws://localhost:8000` by default.

Within ~10 seconds of the stack being up, the Vehicle Tracking page should
show buses moving along their routes.

---

## 7. RabbitMQ

The stack uses RabbitMQ as a durable buffer between MQTT ingestion and the
database. MQTT subscribers enqueue positions and occupancy events; separate
worker processes consume from RabbitMQ and do the DB writes. This decouples
ingest from persistence — a slow or stalled database no longer stalls the
MQTT consumer.

### Connection details

| Setting | Value |
|---|---|
| AMQP URL (inside Docker) | `amqp://spt:spt@rabbitmq:5672/` |
| AMQP URL (from host, native dev) | `amqp://spt:spt@localhost:5672/` |
| Management UI | `http://localhost:15672` |
| Management UI login | `spt` / `spt` |

### Why `spt`/`spt`, not `guest`/`guest`

RabbitMQ's built-in `guest` user is restricted to **loopback connections
only**. That works for the management UI on `localhost:15672`, but the
`backend` container connecting to `rabbitmq:5672` over the Compose network is
**rejected** by `guest`. So the broker is configured with a non-`guest` user:

```yaml
environment:
  RABBITMQ_DEFAULT_USER: spt
  RABBITMQ_DEFAULT_PASS: spt
```

> **Production must override these credentials.** They exist for local dev
> only. Set `RABBITMQ_DEFAULT_USER` / `RABBITMQ_DEFAULT_PASS` (and the
> corresponding `RABBITMQ_URL`) from your secrets manager in any deployed
> environment.

### Persistence

Queued messages are stored in the `rabbitmq_data` named volume, so
`docker compose restart rabbitmq` keeps them. To drop queued messages on
purpose:

```bash
docker compose down -v rabbitmq
```

### Healthcheck

`rabbitmq` uses `rabbitmq-diagnostics -q ping` with a 30-second
`start_period` (first boot initializes the Erlang cookie and Mnesia).
`backend.depends_on.rabbitmq.condition: service_healthy` means the backend
will not start until the broker answers.

### Verifying

```bash
docker compose ps rabbitmq          # expect (healthy)
curl.exe -s -o NUL -w "%{http_code}`n" http://localhost:15672   # PowerShell: expect 200
# or, portable:
(Invoke-WebRequest -UseBasicParsing http://localhost:15672).StatusCode
```

### Workers

Two worker processes consume from RabbitMQ:

| Worker | Queue | What it does |
|---|---|---|
| `gps-worker` | `positions` | Runs `process_gps_update` per message: updates `vehicles`, inserts `telemetry`, fires alerts. |
| `occupancy-worker` | `occupancy` | Runs `occupancy_service.record` per message: inserts occupancy + passengers, updates `vehicles.current_occupancy`, upserts analytics, broadcasts `vehicle_occupancy_updated` on insert. |

Both are started by `docker compose up -d`. Each runs as its own container,
scales horizontally (`docker compose up -d --scale gps-worker=3`), and uses
the **pull model** (`queue.get()` in a loop, not `basic.consume`) — so
`rabbitmqctl list_consumers` shows **nothing** and `list_queues`'s
consumer-count column reads **0**. That's expected, not a fault; the worker's
connection is visible in `rabbitmqctl list_connections`. See
`docs/Architecture.md` §14.2.

To watch a worker process messages:

    docker compose logs -f gps-worker
    # "Processed position for vehicle ... (correlation_id=..., status=processed)"

### Dead-letter queues

Each main queue has a companion `{queue}.dlq` (`positions.dlq`,
`occupancy.dlq`). A message that fails `WORKER_MAX_RETRIES` (default 3) times
is published there as a `DLQEnvelope` — original body, error type/message,
attempt count, source queue, timestamp — and persisted in the
`rabbitmq_data` volume.

**Inspect and replay** with the CLI (inside the backend container or a venv
with `aio-pika`):

    # List messages (peek — messages stay in the DLQ):
    docker compose exec backend python -m scripts.inspect_dlq positions

    # JSON output (for scripting):
    docker compose exec backend python -m scripts.inspect_dlq positions --json

    # Replay the Nth message (1-based, current queue order) to the main
    # queue and remove it from the DLQ:
    docker compose exec backend python -m scripts.inspect_dlq positions --replay 2

Listing is a peek: the CLI fetches messages unacked, displays them, and
requeues them (`nack(requeue=True)`) — so it never loses or reorders
messages. Replaying strips `x-retry-count` (fresh retry budget) and republishes
the original body to the main queue.

---

## 8. Verify It Works

- [ ] `docker compose ps` — seven services `Up`, `backend`/`db`/`redis`/`rabbitmq` `(healthy)`
- [ ] `http://localhost:15672` — RabbitMQ UI loads (`spt` / `spt`)
- [ ] `http://localhost:8001/status` — GPS service reports OK
- [ ] `http://localhost:8002/status` — Passenger service reports OK
- [ ] `http://localhost:5173` — log in (see [README → Demo Credentials](../README.md#demo-credentials))
- [ ] Vehicle Tracking page shows at least one bus moving, refreshed every ~5 s
- [ ] `docker compose logs -f backend` shows MQTT position events being received

---

## 9. Running Tests

From the repository root (uses the repo-root `.venv`):

```powershell
./.venv/Scripts/python.exe -m pytest backend/tests -q
```

Inside the container (same tests, container's Python):

```bash
docker compose exec backend pytest -q
```

The test suite uses in-memory SQLite, not Postgres, so it does not need the
stack running. Tests marked `@pytest.mark.integration` do need the stack
(RabbitMQ in particular) and are skipped by default:

```bash
./.venv/Scripts/python.exe -m pytest backend/tests -q -m integration
```

---

## 10. Native Development (Advanced, Optional)

Only needed if you want to run `uvicorn` on the host with hot-reload instead
of inside Docker. Everything except the backend still runs in Compose.

```bash
# From the repo root
python -m venv .venv
.\.venv\Scripts\Activate.ps1      # PowerShell
pip install -r backend/requirements.txt

# Bring up only the infrastructure
docker compose up -d db redis mqtt rabbitmq
```

In `backend/.env`, switch the host names to `localhost`:

```env
DATABASE_URL=postgresql+asyncpg://transport:transport@localhost:5432/transport_db
REDIS_URL=redis://localhost:6379/0
RABBITMQ_URL=amqp://spt:spt@localhost:5672/
```

Then, from `backend/`:

```bash
alembic upgrade head
python -m app.core.seed
uvicorn main:app --reload --port 8000
```

> The Docker path is canonical. Native dev is supported for backend iteration
> only; `gps_service` and `passenger_service` are expected to run in Compose.

---

## 11. Common Issues

| Problem | Cause | Fix |
|---|---|---|
| `backend` crash-loops on start | Required setting missing from `backend/.env` | Ensure `SECRET_KEY`, `CORS_ORIGINS`, `DATABASE_URL`, `REDIS_URL` are all present |
| `connection refused` on DB | `db` container not up | `docker compose up -d db`; check `docker compose ps` |
| `backend` stuck waiting to start | `rabbitmq` not `healthy` yet | `docker compose logs rabbitmq`; first boot can take ~30 s |
| MQTT subscriber silent | `mqtt` container not up | `docker compose ps mqtt`; `docker compose logs mqtt` |
| `alembic: No module named 'app'` | Running from wrong dir / venv not active | `docker compose exec backend alembic ...` (recommended), or activate `.venv` and `cd backend` |
| Frontend shows stale data | Backend not reachable | Confirm `http://localhost:8000/docs` loads and `VITE_API_URL` is set |
| WebSocket not connecting | Redis down | `docker compose up -d redis` |
| `guest` login rejected on RabbitMQ | Connecting over network as `guest` | Use `spt` / `spt` (see section 7) |
| Worker `(healthy)` but queue grows | `pgrep` checks process liveness, not consumption | Check `rabbitmqctl list_queues name messages` — if `positions` grows unboundedly, the worker is connected-but-not-consuming. Restart it: `docker compose restart gps-worker` |
| DLQ inspector hangs | broker down, or a `connect_robust` retry loop | `docker compose ps rabbitmq` — the inspector needs a reachable broker |
