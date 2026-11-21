"""Consumer interface for the queue abstraction layer.

``QueueConsumer`` is a structural protocol. Implementations run a long-lived
loop that pulls messages from a queue and invokes a handler per message.

The handler receives a **dict** (the deserialized JSON body), not a
``BaseModel``. Deserialization to the domain-specific schema
(``PositionMessage``, ``OccupancyMessage``) is the worker's job — the
consumer is generic across queues. Keeping the consumer unaware of message
shapes also means the same consumer class can serve both workers in Phase 2
and Phase 3.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Protocol, runtime_checkable

MessageHandler = Callable[[dict], Awaitable[None]]
"""A coroutine that processes one message body. Raising indicates failure;
returning normally indicates success (and therefore ACK)."""


@runtime_checkable
class QueueConsumer(Protocol):
    """Consumes messages from a named queue and invokes a handler for each."""

    async def consume(
        self,
        queue_name: str,
        handler: MessageHandler,
        *,
        stop: asyncio.Event,
    ) -> None:
        """Consume ``queue_name``, invoking ``handler`` for each message,
        until ``stop`` is set.

        Implementations must:
        - Use a bounded prefetch (``prefetch_count=1`` in the aio-pika impl)
          so a single slow handler cannot unboundedly buffer messages.
        - ACK on handler success. On handler exception, apply the retry
          policy: re-publish with an incremented ``x-retry-count`` header
          and ACK the original, up to ``max_retries``; beyond that, drop
          (or route to a DLQ, once Phase 4 lands). Retry policy lives in
          the consumer because the retry count must travel with the
          message via headers, which only the consumer can see.
        - Finish the in-flight message before exiting when ``stop`` is set.
          The handler's ACK/NACK/re-publish must complete before
          ``consume`` returns.
        """
        ...
