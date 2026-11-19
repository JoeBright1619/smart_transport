"""Producer interface for the queue abstraction layer.

``QueueProducer`` is a structural protocol, not a base class: any object with
a matching ``publish`` coroutine satisfies it. This lets tests use an
in-memory fake and lets the production ``aio-pika`` implementation live in
``app.queue.rabbitmq`` without importing a shared base.

The producer accepts a ``BaseModel`` (not a dict) and is responsible for
serializing it to JSON before handing it to the broker.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel


@runtime_checkable
class QueueProducer(Protocol):
    """Publishes validated messages to a named queue."""

    async def publish(self, queue_name: str, message: BaseModel) -> None:
        """Serialize ``message`` to JSON and publish it to ``queue_name``.

        Implementations must:
        - Declare ``queue_name`` if it does not exist.
        - Surface publish failures to the caller (e.g. publisher-confirm
          nacks). Do not swallow them.
        - Use a durable queue so messages survive a broker restart.

        ``message`` is a Pydantic model — call ``message.model_dump_json()``
        (not ``model_dump()``) so the wire format is stable JSON with the
        project's snake_case field names.
        """
        ...
