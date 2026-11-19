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

from typing import Awaitable, Callable, Protocol, runtime_checkable

MessageHandler = Callable[[dict], Awaitable[None]]
"""A coroutine that processes one message body. Raising indicates failure;
returning normally indicates success (and therefore ACK)."""


@runtime_checkable
class QueueConsumer(Protocol):
    """Consumes messages from a named queue and invokes a handler for each."""

    async def consume(self, queue_name: str, handler: MessageHandler) -> None:
        """Consume ``queue_name``, invoking ``handler`` for each message.

        Implementations must:
        - Use a bounded prefetch (``prefetch_count=1`` in the aio-pika impl)
          so a single slow handler cannot unboundedly buffer messages.
        - ACK on handler success, NACK on handler exception. Retry/DLQ policy
          lives above this layer (Phase 2/3 workers), not inside the consumer.
        - Run until cancelled. On cancellation, finish the in-flight message
          (do not abandon it mid-handler) then exit cleanly.

        The handler raises on failure; the consumer translates that into a
        NACK. A handler that swallows its own exceptions is a bug.
        """
        ...
