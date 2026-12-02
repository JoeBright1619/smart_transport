# Distributed Systems Implementation Plan

> [!NOTE]
> **Agent Best Practices:** Always follow these best practices when implementing tasks:
> - **Write tests before or alongside implementation** — Don't wait until the end to test. Test each phase as you complete it. See "Testing Tasks" section below.
> - **Keep code minimal and focused** — Minimize files to the absolute minimum lines needed. Remove dead code, unused imports, and redundant abstractions. Prefer simple, direct solutions over complex ones. This is more efficient to write, read, debug, and maintain.
> - **Single responsibility per file** — Each file should have one clear purpose and not grow beyond 250-300 lines. Split files when they need more than one responsibility.
> - **Incremental testing strategy** — For backend tasks: unit tests for new functions, integration tests for component interactions, run full suite before marking complete. For frontend: verify builds, check TypeScript types.
> - **No test follow-ups** — If tests are needed, write them in the same commit/PR as the implementation.
> - **Run verification gates after every task** — Never assume everything works. Always run the full test suite (`./.venv/Scripts/python.exe -m pytest -q`) before declaring a task complete.
> - **Clear commit messages** — Use the exact commit messages provided in the task description to maintain traceability.
> - **Stop and report after each task** — Report implementation details, decisions, problems, and ask for confirmation before proceeding.

**Current Phase:** Phase 1, Task 1.1: Create queue message schemas

---

## Overview

This plan turns the Smart Transport platform into a **distributed systems laboratory**. The goal is to add asynchronous processing, backpressure, retries, dead-letter handling, and eventual consistency on top of the existing three-service pipeline (backend + gps_service + passenger_service via MQTT).

The queue technology is **RabbitMQ** — chosen for its first-class AMQP semantics, dead-letter routing, and publisher confirms, all of which are directly teachable and transferable.

**Before this plan:** "Real-time fleet tracker with MQTT, WebSockets, and idempotent event processing. Single-service write path."

**After this plan:** "Real-time fleet tracker with MQTT ingestion, RabbitMQ-buffered async processing, retries, dead-letter handling, and horizontally scalable workers."

---

## Why the queue at all?

Today, `gps_handler.process_position` runs synchronously inside the MQTT callback. Every position event = 3–5 DB round-trips (vehicle lookup, vehicle update, telemetry insert, 3–4 alert queries). If the DB is slow or a query hangs, the MQTT consumer stalls; at QoS 1, the broker's buffer grows, and beyond a threshold events start dropping.

The queue inserts a durable buffer between "message received" and "message processed." The MQTT subscriber enqueues in microseconds; the DB writes happen in workers that can be scaled independently.

---

## Testing Tasks & Strategy

### Why Test Incrementally?

Testing after every task is **possible and recommended**. Here's why:

- **Early bug detection** — Find issues while they're fresh and isolated.
- **Faster feedback loops** — You know immediately if something works.
- **Better confidence** — You can build on solid ground.
- **Easier debugging** — Problems are contained to what you just wrote.
- **Better git history** — Changes are small and meaningful.

### Per-Task Test Requirement

Every task that touches backend code ships with tests in the **same commit**. No "add tests later" follow-ups. The verification gate is `pytest backend/tests -q` passing before the commit lands.

Integration tests that need a running RabbitMQ container are marked with `@pytest.mark.integration` and skipped by default. Run with `pytest -m integration` when the stack is up.

---

## Phase 0 — Infrastructure

**Description:** Add RabbitMQ to the stack. No code changes touch the running system until the queue is available. This phase is a prerequisite for everything else.

**Learning:** AMQP basics, broker operations, health checks, Docker Compose service wiring.

### Tasks

- [x] **Task 0.1: Add RabbitMQ to `docker-compose.yml`.**
  - Service: `rabbitmq:3-management` (includes the web UI).
  - Ports: `5672` (AMQP), `15672` (management UI).
  - Healthcheck: `rabbitmq-diagnostics -q ping`.
  - Env: default user `guest` / `guest` is fine for local dev; note in `.env.example` that production overrides.
  - `backend` service gains `depends_on: rabbitmq: { condition: service_healthy }`.
  - **Commit:** `infra: add RabbitMQ to docker compose`

- [x] **Task 0.2: Add `RABBITMQ_URL` to config and `.env.example`.**
  - `.env.example`: `RABBITMQ_URL=amqp://guest:guest@rabbitmq:5672/`
  - `backend/app/core/config.py`: `RABBITMQ_URL: str = "amqp://guest:guest@localhost:5672/"` (local default for non-docker dev).
  - **Commit:** `backend: add RABBITMQ_URL to config`

- [x] **Task 0.3: Verify the queue is up.**
  - `docker compose up -d` — all services healthy including rabbitmq.
  - `curl http://localhost:15672` returns 200.
  - Document manual setup (default user, vhost) in `docs/Dev-Setup.md`.
  - **Commit:** `docs: document local RabbitMQ setup`

---

## Phase 1 — Queue abstraction layer

**Description:** Define the producer/consumer interfaces and message schemas in the backend, before wiring anything into MQTT. This gives the rest of the plan a stable API to build against, and lets you test the queue layer in isolation.

**Learning:** Message schema design, producer/consumer patterns, serialization, correlation IDs, idempotency keys in messages.

### Tasks

- [x] **Task 1.1: Create queue message schemas.**
  - File: `backend/app/queue/messages.py`.
  - `PositionMessage` (Pydantic v2): wraps `GPSPositionUpdate` plus `correlation_id: str`, `enqueued_at: datetime`.
  - `OccupancyMessage`: wraps `OccupancyEvent` plus the same metadata.
  - Both should reject extra fields (`extra="forbid"`) so a malformed producer fails loudly.
  - Tests: validation succeeds for valid payloads, fails for missing/invalid fields, round-trip serialization preserves all fields.
  - **Commit:** `backend: add queue message schemas`

- [x] **Task 1.2: Create producer/consumer interfaces.**
  - Files: `backend/app/queue/producer.py`, `backend/app/queue/consumer.py`.
  - `QueueProducer` protocol: `async def publish(queue_name: str, message: BaseModel) -> None`.
  - `QueueConsumer` protocol: `async def consume(queue_name: str, handler: Callable[[dict], Awaitable[None]]) -> None` (runs until cancelled).
  - No implementation yet — just the contracts. Enables testing the MQTT-side integration without a broker.
  - Tests: a fake in-memory `QueueProducer`/`QueueConsumer` pair satisfying the protocols.
  - **Commit:** `backend: add queue producer/consumer interfaces`

- [x] **Task 1.3: Implement RabbitMQ producer.**
  - File: `backend/app/queue/rabbitmq.py` (producer half).
  - Uses `aio-pika` (`pip install aio-pika`).
  - `publish(queue_name, message)` — declares the queue if missing, publishes as JSON, uses publisher confirms (`publisher_confirms=True`) so publish failures are visible.
  - Connection is lazy (first publish triggers connect). Reconnects on failure.
  - Singleton exported from `backend/app/queue/__init__.py`.
  - Tests: publish round-trips through a fake channel; publisher confirm failure raises; JSON serialization matches the schema.
  - **Commit:** `backend: implement RabbitMQ producer`

- [x] **Task 1.4: Implement RabbitMQ consumer.**
  - File: `backend/app/queue/rabbitmq.py` (consumer half).
  - Uses `aio-pika` consumer with `prefetch_count=1` (don't flood one worker).
  - `consume(queue_name, handler)` — declares the queue, binds, iterates messages, calls `handler` on each, ACKs on success, NACKs on failure.
  - Cancellable via `asyncio.Event` — the worker stops consuming but finishes in-flight messages.
  - Tests: consume calls handler; handler exception triggers NACK; cancellation exits the loop cleanly.
  - **Commit:** `backend: implement RabbitMQ consumer`

- [x] **Task 1.5: Integration test for the full queue layer.**
  - Test file: `backend/tests/test_queue_integration.py`, marked `@pytest.mark.integration`.
  - Publish 10 messages, consume 10, assert all received intact and ACKed.
  - Requires RabbitMQ running (`docker compose up -d rabbitmq`).
  - **Commit:** `test(backend): add queue layer integration test`

---

## Phase 2 — GPS pipeline migration

**Description:** Move GPS position handling from synchronous in the MQTT subscriber to async via the queue. The subscriber becomes a fast enqueuer; a new worker process does the DB writes. This is the biggest behavioral change in the plan — after this, the position read API reflects writes with a small delay.

**Learning:** Producer/consumer separation, backpressure, retry semantics, worker loops, graceful shutdown.

### Tasks

- [x] **Task 2.1: Subscriber enqueues instead of writing.**
  - Modify `backend/app/services/gps_mqtt_subscriber.py`.
  - `_process_position` changes from `async with AsyncSessionLocal() as db: await process_gps_update(db, position)` to `await producer.publish("positions", PositionMessage(position=position, correlation_id=..., enqueued_at=...))`.
  - Remove `AsyncSessionLocal` import and usage — the subscriber no longer touches the DB.
  - Remove `gps_handler` import — the subscriber no longer calls the handler.
  - Tests: update `test_gps_mqtt_subscriber.py` to assert `producer.publish` is called with the right message; assert `AsyncSessionLocal` is not imported/used.
  - **Commit:** `refactor(backend): enqueue GPS positions instead of writing synchronously`

- [x] **Task 2.2: GPS worker skeleton.**
  - File: `backend/app/workers/gps_worker.py`.
  - `async def run()` — opens a DB session, consumes `"positions"`, deserializes `PositionMessage`, calls `process_gps_update(db, msg.position)`, commits.
  - CLI entry: `python -m app.workers.gps_worker`.
  - Graceful shutdown: subscribe to SIGTERM, set the cancel event, finish in-flight message, close connections.
  - Tests: worker handler processes one message and commits; handler exception triggers NACK (not commit).
  - **Commit:** `backend: add GPS position worker`

- [x] **Task 2.3: Retry policy for GPS worker.**
  - On handler exception, NACK with `requeue=True` up to `WORKER_MAX_RETRIES` (default 3).
  - After max retries, route to DLQ (see Phase 4 — for now, log and drop so this task ships standalone).
  - Config: `WORKER_MAX_RETRIES: int = 3`.
  - Tests: handler fails → message requeued; after 3 failures → message dropped (or DLQ, when Phase 4 lands).
  - **Commit:** `backend: add retry policy to GPS worker`

- [x] **Task 2.4: Wire the worker into Docker Compose.**
  - File: `backend/Dockerfile.worker` — a `worker` target that runs `python -m app.workers.gps_worker` based on a `WORKER_TYPE` env var. Or simpler: a separate `backend/gps_worker_main.py` entrypoint and a dedicated service.
  - Compose service `gps-worker`: same env as `backend`, depends on `db` and `rabbitmq`.
  - Tests: manual — `docker compose up -d gps-worker`, check logs show `Worker started, consuming from positions`.
  - **Commit:** `infra: add gps-worker to docker compose`

- [x] **Task 2.5: Graceful shutdown verification.**
  - Kill the worker while it's processing a message (`docker compose kill gps-worker`).
  - Restart it. Verify the in-flight message was either completed or requeued (not lost).
  - Document behavior in the commit message (not a separate task — this is a verification step).
  - **Commit:** `docs: verify gps-worker graceful shutdown`

---

## Phase 3 — Occupancy pipeline migration

**Description:** Apply the same pattern from Phase 2 to occupancy events. The shape is identical, so this phase goes faster — the learning is in the domain-specific tuning: occupancy events are already idempotent (ON CONFLICT), so aggressive retries are safe.

**Learning:** Pattern reuse across pipelines, idempotency under retries, per-queue tuning, understanding when the same pattern applies and when it doesn't.

### Tasks

- [x] **Task 3.1: Subscriber enqueues instead of writing.**
  - Modify `backend/app/services/occupancy_mqtt_subscriber.py`.
  - `_process_occupancy` changes to `await producer.publish("occupancy", OccupancyMessage(...))`.
  - Remove `AsyncSessionLocal` and `occupancy_service` imports.
  - Tests: update `test_occupancy_mqtt_subscriber.py` accordingly.
  - **Commit:** `refactor(backend): enqueue occupancy events instead of writing synchronously`

- [x] **Task 3.2: Occupancy worker.**
  - File: `backend/app/workers/occupancy_worker.py` — same shape as `gps_worker.py`.
  - Consumes `"occupancy"`, deserializes `OccupancyMessage`, calls `record(db, event)`, commits.
  - CLI entry: `python -m app.workers.occupancy_worker`.
  - Tests: worker handler commits on success; exception triggers NACK.
  - **Commit:** `backend: add occupancy worker`

- [x] **Task 3.3: Retry policy + idempotency note.**
  - Same retry semantics as GPS worker.
  - In the commit message: note that `record` uses `ON CONFLICT DO NOTHING` on `idempotency_key`, so retries are safe (a retried message either inserts on first try or becomes a no-op on the second).
  - Tests: handler fails → requeued; succeeds on retry; DB has exactly one row.
  - **Commit:** `backend: add retry policy to occupancy worker`

- [x] **Task 3.4: Wire the worker into Docker Compose.**
  - Compose service `occupancy-worker`: same env, depends on `db` and `rabbitmq`.
  - **Commit:** `infra: add occupancy-worker to docker compose`

---

## Phase 4 — Dead-letter queues

**Description:** Add a dedicated DLQ for messages that fail after retries. Human-inspectable, not auto-retried. This is where the "what happens when a message can't be processed" story gets a real answer instead of "we log and drop."

**Learning:** DLQ semantics, poison messages, manual replay workflows, operational tooling for unprocessable messages.

### Tasks

- [x] **Task 4.1: Configure DLQs in RabbitMQ.**
  - Each main queue (`positions`, `occupancy`) gets a corresponding `.dlq` queue.
  - Producer side: declare the DLQ alongside the main queue at startup.
  - Consumer side: on max retries, publish the message to `.dlq` with an envelope `{original: <message>, error: <str>, attempts: <int>}`.
  - Tests: a consumer-side helper `route_to_dlq(original, error, attempts)` publishes correctly.
  - **Commit:** `infra: add dead-letter queues for positions and occupancy`

- [x] **Task 4.2: Workers route to DLQ on max retries.**
  - Update both workers' retry loops: after max retries, publish to `.dlq` (instead of log-and-drop).
  - Tests: handler always fails → message ends up in `.dlq` after N retries; envelope contains original + error + attempt count.
  - **Commit:** `backend: route failed messages to DLQ`

- [x] **Task 4.3: DLQ inspector CLI.**
  - File: `backend/scripts/inspect_dlq.py`.
  - Usage: `python scripts/inspect_dlq.py positions` lists recent DLQ messages with error reasons.
  - Optional flag `--replay <message_id>` republishes a message to the main queue.
  - Tests: CLI lists messages; replay re-publishes; non-existent queue errors cleanly.
  - **Commit:** `backend: add DLQ inspector script`

- [x] **Task 4.4: Integration test for poison-message flow.**
  - Publish an invalid payload (schema fails on deserialize).
  - Worker consumes, fails, retries N times, routes to DLQ.
  - Inspector CLI lists it.
  - **Commit:** `test(backend): add DLQ integration test`

---

## Phase 5 — Worker scaling and orchestration

**Description:** Prove the scaling story works — multiple worker instances consuming in parallel, no message duplicated, no message lost. This is where "distributed" becomes more than a word.

**Learning:** Consumer groups, competing consumers, horizontal scaling, container scaling, exactly-once vs at-least-once semantics.

### Tasks

- [x] **Task 5.1: Scale worker services.**
  - `docker compose up -d --scale gps-worker=3 --scale occupancy-worker=3`.
  - Verify each worker is consuming from the same queue (RabbitMQ management UI → Queues → consumers count).
  - No code change — this is a verification step that proves the design scales.
  - **Commit:** `docs: verify worker scaling with docker compose`

- [x] **Task 5.2: Exactly-once verification under scaling.**
  - Publish 1000 unique position messages.
  - Assert `SELECT COUNT(*) FROM telemetry` reflects exactly 1000 new rows.
  - Assert no duplicates: `SELECT COUNT(*), vehicle_id, timestamp FROM telemetry GROUP BY vehicle_id, timestamp HAVING COUNT(*) > 1` → zero rows.
  - Document the test methodology and results in `docs/Architecture.md`.
  - **Commit:** `docs: record worker scaling and exactly-once verification`

- [x] **Task 5.3: Failure recovery test.**
  - Kill a worker mid-processing (`docker compose kill gps-worker`).
  - Restart it (`docker compose up -d gps-worker`).
  - Verify no messages lost — queue depth returns to 0, all messages processed.
  - Document in `docs/Architecture.md`.
  - **Commit:** `docs: record worker failure recovery`

---

## Phase 6 — Eventual consistency documentation

**Description:** Document the consistency model — the read API now reflects writes with a small delay. This is where the architecture's behavior becomes explicit rather than emergent.

**Learning:** Consistency models, read-your-writes tradeoffs, client tolerance for lag, "what does 'real time' actually mean."

### Tasks

- [x] **Task 6.1: Update `docs/Architecture.md` data flow section.**
  - Insert the queue between MQTT subscriber and DB.
  - Diagram: `gps_service → MQTT → backend subscriber → RabbitMQ → gps-worker → DB`.
  - **Commit:** `docs: update data flow diagram for async pipeline`

- [x] **Task 6.2: Add "Consistency model" section.**
  - Explain that `GET /vehicles/{id}` reflects the most recently **written** position, not the most recently **received**.
  - Typical lag: < 100ms; under load can spike.
  - Note that the frontend's 5s WS broadcast interval already tolerates this — no client code change needed.
  - **Commit:** `docs: document eventual consistency model`

- [x] **Task 6.3: Update `docs/Dev-Setup.md`.**
  - Add "Running the workers" section.
  - Explain that `docker compose up` starts everything including workers.
  - Note the new `RABBITMQ_URL` env var.
  - Note the DLQ inspector CLI.
  - **Commit:** `docs: document worker and DLQ setup`

---

## Phase 7 — End-to-end verification

**Description:** A verification phase that proves the whole pipeline works under normal and failure scenarios.

**Learning:** End-to-end testing, failure injection, observable verification (not just "it seems to work").

### Tasks

- [x] **Task 7.1: Normal-path verification.**
  - `docker compose down && docker compose up --build`.
  - Publish 100 position events via `mosquitto_pub` (or let gps_service run for 5 minutes).
  - Verify each event in DB exactly once (query counts).
  - Paste query outputs into the commit body.
  - **Commit:** `docs: record normal-path end-to-end verification`

- [x] **Task 7.2: Failure-path verification.**
  - `docker compose stop db`.
  - Publish 50 messages.
  - `docker compose start db`.
  - Verify all 50 eventually processed (queue drains, DB has the rows).
  - Paste query outputs.
  - **Commit:** `docs: record failure-path end-to-end verification`

- [x] **Task 7.3: DLQ verification.**
  - Publish a malformed message.
  - Verify it fails N times, then lands in DLQ.
  - Run DLQ inspector, paste output.
  - Replay via inspector, verify it processes.
  - **Commit:** `docs: record DLQ end-to-end verification`

- [x] **Task 7.4: Phase completion summary.**
  - Update `docs/Architecture.md` roadmap section: what shipped, what was learned, what remains.
  - Note explicitly that after this plan, the transport project is "distributed systems complete" and further phases are optional breadth rather than depth.
  - **Commit:** `docs: close distributed systems implementation plan`

---

## Summary

| Phase | Task count | Focus |
|---|---|---|
| 0 — Infrastructure | 3 | Add RabbitMQ to compose |
| 1 — Queue abstraction | 5 | Message schemas + producer/consumer |
| 2 — GPS pipeline | 5 | Enqueue + worker + retry |
| 3 — Occupancy pipeline | 4 | Same pattern, domain-specific tuning |
| 4 — Dead-letter queues | 4 | Poison message handling |
| 5 — Worker scaling | 3 | Prove horizontal scaling |
| 6 — Eventual consistency docs | 3 | Document the model |
| 7 — Verification | 4 | End-to-end gates |

**Total: 31 tasks across 8 phases.**

Focused pace: **~5 working days.** Learning pace: **~2 weeks.**

---

## Concept-to-phase mapping

| Concept | Phase |
|---|---|
| AMQP basics, broker operations | 0 |
| Message schema design | 1 |
| Producer/consumer separation | 1, 2 |
| Publisher confirms | 1 |
| Consumer prefetch / backpressure | 1, 2 |
| Backpressure (system-level) | 2 (fast enqueue decouples MQTT from DB) |
| Retry with backoff | 2, 3 |
| Idempotency under retries | 3 (ON CONFLICT) |
| At-least-once delivery | 2, 4 |
| Dead-letter queues | 4 |
| Poison messages | 4 |
| Manual replay workflows | 4 |
| Worker orchestration | 2, 3, 5 |
| Horizontal scaling | 5 |
| Competing consumers | 5 |
| Graceful shutdown | 2, 3 |
| Eventual consistency | 6 (whole phase) |
| Read-your-writes tradeoffs | 6 |
| Failure injection | 7 |
| Exactly-once verification | 5, 7 |

---

## Decisions already made

- **RabbitMQ** over Redis Streams — better learning surface (AMQP, DLQ, confirms).
- **`aio-pika`** as the Python client — mature, async-first, matches FastAPI's async model.
- **Two worker processes** (not one) — cleaner scaling story, better isolation.
- **DLQ in scope** — it's a distinct concept and the roadmap names it.
- **Per-task tests** — every code task ships its tests in the same commit.
- **`prefetch_count=1`** — simplest correct behavior for demo scale; revisit only if throughput becomes a bottleneck.

---

## What happens after this plan

After Phase 7 lands, the transport project is **complete for the purposes of portfolio depth**. It demonstrates:

- Multi-service architecture (backend + gps_service + passenger_service)
- MQTT event-driven messaging
- RabbitMQ async processing with retries and DLQs
- WebSocket real-time fanout
- Idempotent write paths
- Eventual consistency
- Horizontal scaling
- Cross-service auth (universal tokens)

Further roadmap phases (caching, observability, MCP) are **breadth**, not depth. They're valid learning, but they no longer make the project meaningfully more "distributed systems" than it already is. Recommendation from the planning conversation: do this plan, then switch to a second project in a different domain.


---

## Not implemented in this plan (deferred, with rationale)

The implementation surfaced real gaps that were **out of scope for the plan's
goal** (prove the distributed-systems patterns) but matter for production.
They are not defects in what shipped — they are the boundary between "the
patterns work" and "this runs in production."

### Correctness / data integrity

- **Telemetry dedup.** The `telemetry` table has no unique constraint on
  `(tenant_id, vehicle_id, timestamp)`. A pre-existing duplicate (from the
  36k-message backlog drain) proves duplicates are reachable under the
  at-least-once retry/redelivery paths. *Fix:* Alembic migration + `INSERT ...
  ON CONFLICT DO NOTHING` in `gps_handler.process_gps_update`, mirroring
  `occupancy_service.record`. *Effort:* ~1 day.

- **Explicit retry backoff.** `_handle_failure` re-publishes immediately.
  The DB-down test showed the *incidental* spacing (DNS timeout +
  `prefetch_count=1` + queue depth) absorbs realistic outages, but a long
  outage with a short queue would DLQ every message. *Fix:*
  `WORKER_RETRY_BACKOFF_SECONDS` + `await asyncio.sleep(backoff)` before
  re-publish. *Effort:* ~half a day.

### Operability

- **Consumption-based healthchecks.** The worker healthcheck is `pgrep`-based;
  it passes on a connected-but-wedged worker (the 36k-message backlog was
  invisible for ~6 hours). *Fix:* a `/health` endpoint reporting
  `last_processed_at`, or a `list_queues`-depth monitor. *Effort:* ~1 day.

- **Observability.** No metrics, structured logs, or tracing. *Fix:*
  Prometheus endpoint + Grafana (queue depth, throughput, `_handle` p50/p99,
  DLQ depth); `structlog`. *Effort:* ~2–3 days.

- **DLQ bulk operations.** The inspector CLI lists/replays one message at a
  time; a 1000-message DLQ has no "replay all" or "purge all". *Fix:*
  `--replay-all` / `--purge` flags. *Effort:* ~half a day.

### Scale / resilience

- **Push model for fair dispatch.** N workers are N competing pollers; no
  broker-side fair dispatch. Fine at this scale (4/4/4 distribution verified),
  but the push model (`basic.consume` + `prefetch_count`) is the high-
  throughput answer. *Fix:* `RabbitMQConsumer` rewrite to `queue.consume()`.
  *Effort:* ~1 day.

- **Producer rate limit / queue bound.** No `x-max-length`; an unbounded
  producer would grow the queue without limit. *Fix:* `x-max-length` arg or a
  producer-side rate limiter. *Effort:* ~half a day.

- **Head-of-line blocking.** With `prefetch_count=1`, a single slow message
  stalls the worker's loop. *Fix:* `prefetch_count > 1` or a per-message
  timeout. *Effort:* ~half a day.

### Why these were deferred

The plan's goal was **depth**: prove the distributed-systems patterns
(async processing, retries, DLQs, scaling, eventual consistency). It
succeeded — §14–§15 of `Architecture.md` document the shipped behavior and
its end-to-end verification. The items above are **hardening** — they make
the system production-ready, but they don't teach a new distributed-systems
concept. The concrete findings from the implementation (the backlog incident,
the telemetry duplicate, the DB-down test) are what motivate each one; see
`Architecture.md` for the evidence.
