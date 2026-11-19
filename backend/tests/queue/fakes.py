"""In-memory fake implementations of the queue protocols.

Not used by production code — these exist so the MQTT-subscriber tests
(Phase 2/3) and the protocol-conformance tests can exercise the
producer/consumer contracts without a running RabbitMQ.
"""

from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable

from pydantic import BaseModel


class FakeQueueProducer:
    """In-memory ``QueueProducer``. Serializes to JSON, as the real one does."""

    def __init__(self) -> None:
        self.queues: dict[str, asyncio.Queue[str]] = {}

    def queue(self, name: str) -> asyncio.Queue[str]:
        if name not in self.queues:
            self.queues[name] = asyncio.Queue()
        return self.queues[name]

    async def publish(self, queue_name: str, message: BaseModel) -> None:
        await self.queue(queue_name).put(message.model_dump_json())


class FakeQueueConsumer:
    """In-memory ``QueueConsumer``. Drains the fake producer's queues."""

    def __init__(self, producer: FakeQueueProducer) -> None:
        self._producer = producer

    async def consume(
        self,
        queue_name: str,
        handler: Callable[[dict], Awaitable[None]],
    ) -> None:
        queue = self._producer.queue(queue_name)
        while True:
            raw = await queue.get()
            try:
                await handler(json.loads(raw))
            except Exception:
                # The real consumer NACKs; the fake re-raises so the test
                # sees the failure. Retry/DLQ behavior is tested at the
                # worker level (Phase 2/3), not here.
                raise
            finally:
                queue.task_done()
